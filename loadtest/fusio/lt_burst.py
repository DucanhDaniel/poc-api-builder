"""Bắn C request cùng lúc (Barrier) vào /lt/static<hậu tố>, in số lượng theo mã HTTP. VIA=netserve: qua nginx TLS.
  python lt_burst.py token            -> lấy token app lt-app, ghi /t/lt.token
  python lt_burst.py rate LIMIT SPAN  -> đặt rate lt-rate
  python lt_burst.py burst C          -> 1 đợt C request song song
"""
import http.client, json, sys, threading, time
from collections import Counter
from lt_common import token, admin_token, load_env, set_rate

env = load_env()
cmd = sys.argv[1]
if cmd == "token":
    open("/t/lt.token", "w").write(token(env["APP_KEY"] + ":" + env["APP_SECRET"]))
    print("token OK")
elif cmd == "rate":
    set_rate(admin_token(), env, int(sys.argv[2]), sys.argv[3])
elif cmd == "burst":
    c = int(sys.argv[2])
    tok = open("/t/lt.token").read().strip()
    import os, ssl
    if os.environ.get("VIA") == "netserve":   # qua nginx, TLS, từ partner-net
        ctx = ssl.create_default_context(cafile="/ca/ca.crt")
        conns = [http.client.HTTPSConnection("netserve", 443, timeout=180, context=ctx) for _ in range(c)]
    else:
        conns = [http.client.HTTPConnection("fusio", 80, timeout=180) for _ in range(c)]
    for k in conns:
        k.connect()                           # mở TCP trước, để lúc thả barrier chỉ còn gửi request
    bar = threading.Barrier(c)
    res, lat = [], []

    def hit(k):
        bar.wait()
        t = time.perf_counter()
        k.request("GET", f"/lt/static{env['SUFFIX']}", headers={"Authorization": "Bearer " + tok, "User-Agent": "lt-burst"})
        r = k.getresponse(); r.read()
        lat.append(time.perf_counter() - t)
        res.append(r.status)

    ts = [threading.Thread(target=hit, args=(k,)) for k in conns]
    t0 = time.perf_counter(); [t.start() for t in ts]; [t.join() for t in ts]
    print(json.dumps({"via": os.environ.get("VIA", "direct"), "c": c, "codes": dict(Counter(res)), "wall_s": round(time.perf_counter() - t0, 2),
                      "max_lat_ms": round(max(lat) * 1000)}))
