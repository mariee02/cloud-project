#!/usr/bin/env python3
"""Load test for Emma (Python 3 only, nothing to install; a graph is drawn if matplotlib is present).

  python tests/loadtest.py --api <api_url> --client-id <client_id> --email test@example.com --password 'Passw0rd1' --users 15 --seconds 90
  add --light to test the API without calling the AI (saves your Gemini free-tier quota)
Take screenshots of this output, the graph, and the CloudWatch dashboard (concurrency rising)."""
import argparse, csv, json, statistics, threading, time, urllib.error, urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--api", required=True)
ap.add_argument("--client-id", required=True)
ap.add_argument("--email", required=True)
ap.add_argument("--password", required=True)
ap.add_argument("--users", type=int, default=15)
ap.add_argument("--seconds", type=int, default=90)
ap.add_argument("--light", action="store_true")
a = ap.parse_args()
region = a.api.split(".")[2]  # https://xxxx.execute-api.<region>.amazonaws.com

req = urllib.request.Request(f"https://cognito-idp.{region}.amazonaws.com/", headers={
    "Content-Type": "application/x-amz-json-1.1", "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth"},
    data=json.dumps({"AuthFlow": "USER_PASSWORD_AUTH", "ClientId": a.client_id,
                     "AuthParameters": {"USERNAME": a.email, "PASSWORD": a.password}}).encode())
token = json.load(urllib.request.urlopen(req))["AuthenticationResult"]["IdToken"]

rows, lock, t0, stop = [], threading.Lock(), time.time(), threading.Event()


def call():
    if a.light:
        r = urllib.request.Request(a.api + "/sessions", headers={"Authorization": "Bearer " + token})
    else:
        r = urllib.request.Request(a.api + "/chat", headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                                   data=json.dumps({"message": "Explain the main ideas in my PDFs in three bullet points"}).encode())
    t = time.time()
    try:
        code = urllib.request.urlopen(r, timeout=40).status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception:
        code = 0
    return code, time.time() - t


def worker(i):
    time.sleep(i * (a.seconds / 2) / a.users)  # ramp up over the first half
    while not stop.is_set():
        code, lat = call()
        with lock:
            rows.append((round(time.time() - t0, 1), code, round(lat, 3)))
        time.sleep(1)


threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(a.users)]
[t.start() for t in threads]
time.sleep(a.seconds)
stop.set()
lat = sorted(r[2] for r in rows)
ok = sum(1 for r in rows if r[1] == 200)
print(f"\nRequests: {len(rows)}   OK: {ok} ({100 * ok / max(len(rows), 1):.1f}%)   Throughput: {len(rows) / a.seconds:.1f} req/s")
print(f"Latency  p50: {statistics.median(lat):.2f}s   p95: {lat[int(len(lat) * .95) - 1]:.2f}s   max: {lat[-1]:.2f}s")
print("Status codes:", {c: sum(1 for r in rows if r[1] == c) for c in sorted({r[1] for r in rows})})
with open("loadtest_results.csv", "w", newline="") as f:
    csv.writer(f).writerows([("second", "status", "latency_s")] + rows)
try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.scatter([r[0] for r in rows], [r[2] for r in rows], c=["tab:green" if r[1] == 200 else "tab:red" for r in rows], s=10)
    ax.set(xlabel="seconds since start (users ramp up to %d)" % a.users, ylabel="response time (s)", title="Emma load test")
    fig.tight_layout(); fig.savefig("loadtest_graph.png", dpi=150)
    print("Saved loadtest_results.csv and loadtest_graph.png")
except ImportError:
    print("Saved loadtest_results.csv (pip install matplotlib to also get a graph)")
