"""Tạo Secret và chép chính sách client cho DAPI trên minikube. Chạy trên VPS (python3 của máy, chỉ thư viện chuẩn),
do up.sh gọi. Không in mật khẩu/secret: giá trị đi thẳng vào `kubectl apply -f -` / `redis-cli -x` qua stdin.

  python3 seed.py secrets <project_dir>          Secret dapi-secrets: mật khẩu dapi_runner, dapi_exporter, dapi_jobs, khóa S3
  python3 seed.py client <project_dir> <user>    Secret dapi-loadtest (client của <user>, lấy như nút Reveal trên SSA)
                                                 + chép chính sách client từ dapi-redis của compose sang dapi-redis
                                                 của cluster, bỏ giới hạn rpm và cho phép dải IP pod (để chạy tải)
"""
import base64
import json
import subprocess
import sys
import urllib.parse
import urllib.request

NET = "poc-data-api-net"


def read_env(project: str) -> dict:
    env: dict = {}
    for line in open(f"{project}/.env", encoding="utf-8").read().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v)       # trùng khóa: lấy dòng đầu
    return env


def apply(obj: dict) -> None:
    subprocess.run(["kubectl", "apply", "-f", "-"], input=json.dumps(obj).encode(), check=True)


def secret(name: str, data: dict) -> None:
    apply({"apiVersion": "v1", "kind": "Secret", "type": "Opaque", "metadata": {"name": name, "namespace": "dapi"},
           "data": {k: base64.b64encode(v.encode()).decode() for k, v in data.items()}})


def ip_of(container: str) -> str:
    return subprocess.check_output(["docker", "inspect", "-f",
                                    f'{{{{(index .NetworkSettings.Networks "{NET}").IPAddress}}}}', container],
                                   text=True).strip()


def post(url: str, body: dict, token: str = "", form: bool = False) -> dict:
    data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
    hd = {"Content-Type": "application/x-www-form-urlencoded" if form else "application/json"}
    if token:
        hd["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, data, hd, method="POST"), timeout=30) as r:
        return json.loads(r.read())


def secrets(project: str) -> None:
    env = read_env(project)
    secret("dapi-secrets", {k: env[k] for k in ("DAPI_RUNNER_PASSWORD", "DAPI_EXPORTER_PASSWORD",
                                                "DAPI_S3_SECRET_KEY", "DAPI_JOBS_DB_PASSWORD")})


def client(project: str, user: str) -> None:
    env = read_env(project)
    tok = post(f"http://{ip_of('poc-keycloak')}:8080/realms/poc/protocol/openid-connect/token", {
        "grant_type": "password", "client_id": "ssa-sim", "username": user, "password": env["LDAP_USER_PASSWORD"],
        "client_secret": env["SSA_SIM_CLIENT_SECRET"], "scope": "openid"}, form=True)["access_token"]
    c = post("http://127.0.0.1:8095/portal/api/me/client/secret/reveal", {}, tok)
    secret("dapi-loadtest", {"CLIENT_ID": c["client_id"], "CLIENT_SECRET": c["client_secret"]})

    raw = subprocess.check_output(["docker", "exec", "poc-dapi-redis", "redis-cli", "GET",
                                   f"dapi:client:{c['client_id']}"], text=True).strip()
    p = json.loads(raw)
    pod_cidr = subprocess.check_output(["kubectl", "get", "nodes", "-o", "jsonpath={.items[0].spec.podCIDR}"],
                                       text=True).strip() or "10.244.0.0/16"
    for g in p["g"].values():
        g["rpm"] = 0                                   # 0 = không giới hạn (GCRA bỏ qua): chạy tải
        g["ips"] = sorted(set(g.get("ips") or []) | {pod_cidr})
    subprocess.run(["kubectl", "-n", "dapi", "exec", "-i", "deploy/dapi-redis", "--", "redis-cli", "-x", "SET",
                    f"dapi:client:{c['client_id']}"], input=json.dumps(p).encode(), check=True,
                   stdout=subprocess.DEVNULL)
    print(f"client {c['client_id']} của {user}: chép chính sách sang cluster, API {', '.join(p['g'])}, "
          f"rpm=0, ips={next(iter(p['g'].values()))['ips']}")


if __name__ == "__main__":
    {"secrets": lambda: secrets(sys.argv[2]), "client": lambda: client(sys.argv[2], sys.argv[3])}[sys.argv[1]]()
