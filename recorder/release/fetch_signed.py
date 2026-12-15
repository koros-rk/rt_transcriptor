"""Download the newest Mozilla-signed rt-recorder from addons.mozilla.org into the given folder.

Uses the AMO API key in WEB_EXT_API_KEY / WEB_EXT_API_SECRET (as web-ext does); prints no secrets.
Usage: python3 recorder/release/fetch_signed.py recorder/release
"""
import base64, hashlib, hmac, json, os, sys, time, uuid, urllib.request, urllib.parse
GUID = "{26d692e0-180b-4275-a05b-fb4184351782}"
out = sys.argv[1]
def b64(b): return base64.urlsafe_b64encode(b).rstrip(b"=")
def token():
    now = int(time.time())
    h = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    p = b64(json.dumps({"iss": os.environ["WEB_EXT_API_KEY"], "jti": str(uuid.uuid4()), "iat": now, "exp": now + 60}).encode())
    s = b64(hmac.new(os.environ["WEB_EXT_API_SECRET"].encode(), h + b"." + p, hashlib.sha256).digest())
    return (h + b"." + p + b"." + s).decode()
def get(url):
    r = urllib.request.Request(url, headers={"Authorization": "JWT " + token(), "User-Agent": "rt-recorder-release"})
    with urllib.request.urlopen(r, timeout=60) as f: return f.read()
url = f"https://addons.mozilla.org/api/v5/addons/addon/{urllib.parse.quote(GUID)}/versions/?filter=all_with_unlisted"
vs = json.loads(get(url))["results"]
for v in vs:
    f = v.get("file") or {}
    print(v["version"], v.get("channel"), f.get("status"), f.get("url"), f.get("hash"))
best = next((v for v in vs if (v.get("file") or {}).get("status") == "public"), None)
if not best: sys.exit("no signed (public) file yet")
data = get(best["file"]["url"])
want = best["file"].get("hash", "")
if want.startswith("sha256:") and hashlib.sha256(data).hexdigest() != want[7:]: sys.exit("hash mismatch")
path = os.path.join(out, f"rt-recorder-firefox-{best['version']}.xpi")
open(path, "wb").write(data)
print("saved", path, len(data))
