"""Rebuilds the project cards in the profile README from the pinned repos.

A card is redrawn only when its repo has a new commit or its text changed.
If a preview can't be captured, the card already in the repo stays.
"""
import base64, datetime, functools, hashlib, html, http.server, io, json, os, re
import subprocess, tempfile, threading, urllib.error, urllib.request
from pathlib import Path
from PIL import Image, ImageStat
from playwright.sync_api import sync_playwright

VERSION = 1            # raise to redraw every card
SETTLE_MINUTES = 10    # give a site time to redeploy after a push
ROOT = Path(__file__).resolve().parent.parent
CARDS = ROOT / "assets" / "cards"
STATE = CARDS / "state.json"
CONFIG = json.loads((ROOT / "cards" / "projects.json").read_text("utf8"))
FORCE = os.environ.get("FORCE") == "true"
MODES = ("dark", "light")

CSS = """
*{box-sizing:border-box;margin:0}body{background:transparent;font-family:Inter,sans-serif}
.dark{--bg:#0d1117;--fg:#f0f3f6;--mut:#9da7b3;--line:#30363d}
.light{--bg:#fff;--fg:#1f2328;--mut:#59636e;--line:#d1d9e0}
#r{width:fit-content}.w{padding:6px;overflow:hidden}
.c{background:var(--bg);border:1px solid var(--line);border-radius:12px;overflow:hidden;color:var(--fg);height:100%}
.p{position:relative;border-bottom:1px solid var(--line);overflow:hidden}
.p img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;object-position:top}
.t{padding:20px 22px}h2{font-size:23px;font-weight:650;letter-spacing:-.3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
p{font-size:17px;line-height:1.42;color:var(--mut);margin-top:8px;display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden}
.s{font-size:15px;margin-top:10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card{width:430px;height:430px}.card .p{height:262px}
.wide{width:860px;height:580px}.wide .p{height:476px}
.wide .t{display:grid;grid-template-columns:1fr auto;column-gap:30px}
.wide p{grid-column:1/3;-webkit-line-clamp:1}.wide .s{grid-column:2;grid-row:1;margin:4px 0 0}
"""


def pinned():
    query = """query($u:String!){user(login:$u){pinnedItems(first:6,types:REPOSITORY){nodes{...on Repository{
      nameWithOwner name description homepageUrl url isPrivate pushedAt
      languages(first:3,orderBy:{field:SIZE,direction:DESC}){nodes{name}}
      defaultBranchRef{target{oid}}}}}}}"""
    if os.environ.get("PINS_FILE"):  # for trying it out locally
        return json.loads(Path(os.environ["PINS_FILE"]).read_text("utf8"))
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        json.dumps({"query": query, "variables": {"u": CONFIG["user"]}}).encode(),
        {"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"], "Content-Type": "application/json"})
    data = json.load(urllib.request.urlopen(req, timeout=30))
    if data.get("errors"):
        raise SystemExit(f"GitHub API: {data['errors']}")
    nodes = data["data"]["user"]["pinnedItems"]["nodes"]
    return [n for n in nodes if n and not n["isPrivate"] and n["defaultBranchRef"]]


def gone(url):
    """Only a clear "not found" counts, so a short outage never removes a link."""
    try:
        urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30).close()
    except urllib.error.HTTPError as err:
        return err.code in (404, 410)
    except Exception:
        pass
    return False


def project(node):
    c = CONFIG["projects"].get(node["nameWithOwner"], {})
    home = node["homepageUrl"] or ""
    site = c.get("site") or (home if home.startswith("https://") else "")
    dead = bool(site) and gone(site)
    return {
        "repo": node["nameWithOwner"], "url": node["url"], "pushed": node["pushedAt"],
        "sha": node["defaultBranchRef"]["target"]["oid"],
        "slug": re.sub(r"[^a-z0-9]+", "-", node["nameWithOwner"].lower()).strip("-"),
        "name": c.get("name") or node["name"],
        "description": c.get("description") or node["description"] or "",
        "stack": c.get("stack") or ", ".join(x["name"] for x in node["languages"]["nodes"]),
        "site": "" if dead else site, "dead": dead,
        "shots": c.get("shots"), "image": c.get("image"), "crop": c.get("crop"), "vite": c.get("vite"),
    }


def has_card(path, wide):
    """True if the card exists in the shape this spot in the layout needs."""
    return path.exists() and (Image.open(path).width > 1000) == wide


def usable(img):
    """A blank or nearly blank picture means the page had not drawn yet."""
    return max(ImageStat.Stat(img.convert("RGB")).stddev) > 6


def visit(browser, url, wide):
    page = browser.new_page(viewport={"width": 1296, "height": 726 if wide else 800}, device_scale_factor=1.5)
    try:
        res = page.goto(url, wait_until="load", timeout=60000)
        if res is None or res.status >= 400:
            raise RuntimeError(f"{url} answered {res and res.status}")
        for _ in range(3):
            page.wait_for_timeout(9000)
            img = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
            if usable(img):
                return img
        raise RuntimeError(f"{url} stayed blank")
    finally:
        page.close()


def fetch_image(url):
    req = urllib.request.Request(url, headers={"User-Agent": "profile-cards"})
    return Image.open(io.BytesIO(urllib.request.urlopen(req, timeout=60).read())).convert("RGB")


def vite_shot(browser, p, wide):
    """Builds a Vite app that has no live site and photographs its home page."""
    env = {k: v for k, v in os.environ.items() if "TOKEN" not in k}
    with tempfile.TemporaryDirectory() as tmp:
        run = functools.partial(subprocess.run, check=True, env=env, timeout=600)
        run(["git", "clone", "-q", "--depth", "1", p["url"], tmp])
        run(["npm", "install", "--ignore-scripts", "--legacy-peer-deps", "--no-audit", "--no-fund"], cwd=tmp)
        run(["npx", "vite", "build", "--outDir", "dist"], cwd=tmp)
        dist = Path(tmp) / "dist"

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **k):
                super().__init__(*a, directory=str(dist), **k)

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            return visit(browser, f"http://127.0.0.1:{server.server_port}/", wide)
        finally:
            server.shutdown()


def readme_image(p):
    """First picture in the repo's README that isn't a badge or a logo."""
    raw = f"https://raw.githubusercontent.com/{p['repo']}/{p['sha']}/"
    try:
        text = urllib.request.urlopen(raw + "README.md", timeout=30).read().decode("utf8", "replace")
    except Exception:
        return None
    for src in re.findall(r"!\[[^\]]*\]\(([^)\s]+)|<img[^>]+src=[\"']([^\"']+)", text):
        src = src[0] or src[1]
        if re.search(r"\.svg|shields\.io|badge|skillicons|logo|icon", src, re.I):
            continue
        try:
            img = fetch_image(src if src.startswith("https://") else raw + src.lstrip("./"))
            if img.width >= 600 and usable(img):
                return img
        except Exception:
            continue
    return None


def capture(browser, p, wide):
    if p["image"]:
        img = fetch_image(f"https://raw.githubusercontent.com/{p['repo']}/{p['sha']}/{p['image']}")
        if p["crop"]:
            x0, y0, x1, y1 = p["crop"]
            img = img.crop((int(x0 * img.width), int(y0 * img.height), int(x1 * img.width), int(y1 * img.height)))
        return [img]
    if p["vite"] and not p["site"]:
        return [vite_shot(browser, p, wide)]
    if p["dead"]:
        raise RuntimeError("its site is gone")
    if p["shots"] or p["site"]:
        urls = p["shots"] if wide and p["shots"] else [(p["shots"] or [p["site"]])[0]]
        return [visit(browser, u, wide) for u in urls]
    return [readme_image(p) or fetch_image(f"https://opengraph.githubassets.com/{p['sha']}/{p['repo']}")]


def fallback(p):
    """For a newly pinned repo whose preview failed: GitHub's own card, or plain grey."""
    try:
        return fetch_image(f"https://opengraph.githubassets.com/{p['sha']}/{p['repo']}")
    except Exception:
        return Image.new("RGB", (1296, 800), "#6e7781")


def data_uri(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def draw(browser, p, shots, wide):
    page = browser.new_page(viewport={"width": 900, "height": 620}, device_scale_factor=2)
    pics = "".join(f'<img src="{data_uri(s)}" style="opacity:{int(i == 0)}">' for i, s in enumerate(shots))
    e = html.escape
    page.set_content(f"""<!doctype html><meta charset=utf-8><style>{CSS}</style><div id=r><div class="w {'wide' if wide else 'card'}">
      <div class=c><div class=p>{pics}</div><div class=t><h2>{e(p['name'])}</h2><p>{e(p['description'])}</p>
      <div class=s>{e(p['stack'])}</div></div></div></div></div>""")
    page.wait_for_function("[...document.images].every(i=>i.complete)")
    for mode in MODES:
        page.evaluate("m=>{document.querySelector('#r').className=m}", mode)

        def snap():
            return Image.open(io.BytesIO(page.locator("#r > div").screenshot(omit_background=True))).convert("RGBA")

        out = CARDS / f"{p['slug']}-{mode}.webp"
        if len(shots) == 1:
            snap().save(out, quality=88, method=6)
            continue
        frames, times = [], []
        for cur in range(len(shots)):
            nxt = (cur + 1) % len(shots)
            for step in range(8):
                page.evaluate("""([a,b,t])=>document.querySelectorAll('.p img').forEach((im,i)=>{
                  const top=Math.max(a,b), f=b>a?t:1-t; im.style.opacity=i===top?f:(i===Math.min(a,b)?1:0)})""",
                              [cur, nxt, step / 8])
                frames.append(snap())
                times.append(60 if step else 3200)
        frames[0].save(out, save_all=True, append_images=frames[1:], duration=times, loop=0, quality=80, method=4)
    page.close()


def picture(path, width, alt):
    return (f'<picture><source media="(prefers-color-scheme: light)" srcset="assets/{path}-light.webp" />'
            f'<img src="assets/{path}-dark.webp" width="{width}" align="top" alt="{html.escape(alt, True)}" /></picture>')


def link(url, *pic):
    return f'<a href="{html.escape(url, True)}">{picture(*pic)}</a>'


def card_html(p, share):
    alt = f"{p['name']}: {p['description']} {p['stack']}."
    return link(p["site"] or p["url"], f"cards/{p['slug']}", f"{share}%", alt)


def buttons_html(p, share):
    if not p["site"]:
        return link(p["url"], "btn-code", "50%", f"{p['name']} code on GitHub")
    size = "" if share == 100 else "-half"
    return (link(p["site"], "btn-site" + size, f"{share // 2}%", f"Visit the {p['name']} site")
            + link(p["url"], "btn-code" + size, f"{share // 2}%", f"{p['name']} code on GitHub"))


def write_readme(wide, pairs):
    lines = []
    for group in ([[wide[0]]] if wide else []) + pairs + [[p] for p in wide[1:]]:
        share = 100 // len(group)
        lines += ["".join(card_html(p, share) for p in group), "".join(buttons_html(p, share) for p in group)]
    block = '<!-- projects:start -->\n<p align="center">\n' + "\n".join(lines) + "\n</p>\n<!-- projects:end -->"
    readme = ROOT / "README.md"
    old = readme.read_text("utf8")
    new, n = re.subn(r"<!-- projects:start -->.*?<!-- projects:end -->", lambda _: block, old, flags=re.S)
    if n != 1:
        raise SystemExit("README.md needs one projects:start / projects:end pair")
    readme.write_text(new, "utf8")


def main():
    projects = [project(n) for n in pinned()]
    if not projects:
        raise SystemExit("No pinned repos came back, so nothing was changed")
    projects.sort(key=lambda p: p["repo"] != CONFIG.get("featured"))
    wide, rest = projects[:1], projects[1:]
    if len(rest) % 2:
        wide.append(rest.pop())
    CARDS.mkdir(parents=True, exist_ok=True)
    state = json.loads(STATE.read_text("utf8")) if STATE.exists() else {}
    fresh, now = {}, datetime.datetime.now(datetime.timezone.utc)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--autoplay-policy=no-user-gesture-required"])
        for p in projects:
            is_wide = p in wide
            look = {k: v for k, v in p.items() if k != "pushed"}
            key = hashlib.sha256(json.dumps([VERSION, is_wide, look], sort_keys=True).encode()).hexdigest()[:16]
            have = all(has_card(CARDS / f"{p['slug']}-{m}.webp", is_wide) for m in MODES)
            prev = state.get(p["repo"])
            if have and prev == key and not FORCE:
                fresh[p["repo"]] = key
                continue
            age = now - datetime.datetime.fromisoformat(p["pushed"].replace("Z", "+00:00"))
            if have and not FORCE and age < datetime.timedelta(minutes=SETTLE_MINUTES):
                print(f"{p['repo']}: pushed just now, waiting for the next run")
                fresh[p["repo"]] = prev
                continue
            try:
                draw(browser, p, capture(browser, p, is_wide), is_wide)
                fresh[p["repo"]] = key
                print(f"{p['repo']}: redrawn")
            except Exception as err:
                print(f"::warning::{p['repo']}: kept the old card ({err})")
                if not have:
                    draw(browser, p, [fallback(p)], is_wide)
                fresh[p["repo"]] = prev
        browser.close()

    write_readme(wide, [rest[i:i + 2] for i in range(0, len(rest), 2)])
    STATE.write_text(json.dumps(fresh, indent=2) + "\n", "utf8")
    keep = {f"{p['slug']}-{m}.webp" for p in projects for m in MODES}
    for f in CARDS.glob("*.webp"):
        if f.name not in keep:
            f.unlink()


if __name__ == "__main__":
    main()
