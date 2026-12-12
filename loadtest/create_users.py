"""Create N buyer accounts and dump their access tokens to tokens.json.
Hit an app instance directly (not through the rate-limited nginx).
usage: python loadtest/create_users.py http://<app-host>:8000 200
"""
import concurrent.futures as cf, json, os, sys, time
import httpx

base, n = sys.argv[1].rstrip("/") + "/api/v1/auth", int(sys.argv[2])

def mk(i):
    with httpx.Client(timeout=60) as c:
        c.post(f"{base}/register", json={"email": f"bench{i}@example.com", "username": f"bench{i}",
                                          "password": "benchpass123", "role": "buyer"})
        r = c.post(f"{base}/login", data={"username": f"bench{i}", "password": "benchpass123"})
        return r.json()["access_token"]

t = time.time()
with cf.ThreadPoolExecutor(16) as ex:
    toks = list(ex.map(mk, range(n)))
out = os.path.join(os.path.dirname(__file__), "tokens.json")
json.dump(toks, open(out, "w"))
print(f"tokens={len(toks)} elapsed={time.time()-t:.1f}s -> {out}")
