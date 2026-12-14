"""Finite loopback job broker and clients. Optional local Codex recommendation."""
import argparse
import concurrent.futures
import hmac
import json
import os
from pathlib import Path
import secrets
import threading
import time
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler
from roof_jobs import AREAS, STAGES, BASE_Z, Survey
from triage import OPTIONS, recommend

PIPELINE = STAGES + ["plan"]

class Broker:
    def __init__(self, survey, output):
        self.survey = survey
        self.output = output
        self.jobs = {k: {} for k in AREAS}
        self.busy, self.count = {}, {}
        self.done = threading.Event()
        self.failed = False

    def log(self, *parts):
        line = time.strftime("%H:%M:%S") + " " + " ".join(map(str, parts))
        print(line, flush=True)
        with (self.output / "events.log").open("a", encoding="utf8") as f:
            print(line, file=f)

    def claim(self, worker):
        now = time.monotonic()
        for area, prior in self.jobs.items():
            if len(prior) == len(PIPELINE):
                continue
            if area in self.busy and self.busy[area][2] > now:
                continue
            stage = PIPELINE[len(prior)]
            key = (area, stage)
            self.count[key] = self.count.get(key, 0) + 1
            if self.count[key] > 3:
                self.failed = True
                self.done.set()
                return {"stop": True}
            lease = secrets.token_hex(12)
            self.busy[area] = (worker, lease, now + (125 if stage == "plan" else 45))
            self.log("claim", worker, area, stage, self.count[key])
            return dict(area=area, stage=stage, lease=lease, prior=prior.copy())
        return {"stop": self.done.is_set()}

    def finish(self, msg):
        area, stage = msg["area"], msg["stage"]
        current = self.busy.get(area)
        if not current or current[:2] != (msg["worker"], msg["lease"]) or current[2] <= time.monotonic():
            return {"stale": True}
        prior = self.jobs[area]
        if stage != PIPELINE[len(prior)]:
            return {"stale": True}
        # Tiny pilot: coordinator can afford an independent recomputation of each numeric result.
        action = msg["result"]["action"] if stage == "plan" else None
        if stage == "plan" and action not in OPTIONS:
            return {"rejected":True}
        expected = self.survey.run(area, stage, prior, action)
        del self.busy[area]
        if expected != msg["result"]:
            self.log("mismatch", area, stage)
            return {"rejected": True}
        prior[stage] = expected
        origin = "codex" if stage == "plan" and msg.get("origin") == "codex" else "rules"
        self.log("done", msg["worker"], area, stage, expected.get("status",""), origin)
        if all(len(v) == len(PIPELINE) for v in self.jobs.values()):
            result = dict(areas=AREAS, base_z=BASE_Z, input_hashes=self.survey.revision, jobs=self.jobs)
            (self.output / "report.json").write_text(json.dumps(result, indent=2), encoding="utf8")
            self.done.set()
        return {"accepted": True}


def serve(broker, key, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if not hmac.compare_digest(self.headers.get("Authorization","").encode(), ("Bearer "+key).encode()):
                return self.send_error(403)
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 16384:
                    raise ValueError()
                msg = json.loads(self.rfile.read(size))
                if msg["revision"] != broker.survey.revision:
                    return self.send_error(409)
                name = msg["worker"]
                if not isinstance(name,str) or not name.isalnum() or len(name)>30:
                    raise ValueError()
                if self.path == "/claim":
                    reply = broker.claim(name)
                elif self.path == "/finish":
                    reply = broker.finish(msg)
                else:
                    return self.send_error(404)
            except (ValueError, KeyError, TypeError, IndexError):
                return self.send_error(400)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

    class Server(HTTPServer):
        def get_request(self):
            conn,addr = super().get_request()
            conn.settimeout(5)
            return conn,addr

    server = Server(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def client(survey, key, port, worker, end, codex=False):
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def send(path, **values):
        data = dict(worker=worker, revision=survey.revision, **values)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/"+path, json.dumps(data).encode(),
                                     {"Authorization":"Bearer "+key, "Content-Type":"application/json"})
        with local.open(req, timeout=40) as r:
            return json.load(r)
    while time.monotonic() < end:
        job = send("claim")
        if job.get("stop"):
            return
        if "area" not in job:
            time.sleep(.25)
            continue
        prior = job.pop("prior")
        action, origin = None, "rules"
        if job["stage"] == "plan":
            action = {"weak_pair":"more_views","check_reference":"check_datum"}.get(
                prior["followup"]["status"],"need_control")
            if codex:
                try:
                    action = recommend(prior)
                    origin = "codex"
                except Exception as exc:
                    print("Codex unavailable, using rules:",type(exc).__name__,flush=True)
        result = survey.run(job["area"], job["stage"], prior, action)
        reply = send("finish", **job, result=result, origin=origin)
        if reply.get("rejected"):
            raise ValueError("任务结果与协调端复算不一致")
    raise TimeoutError("本轮工作时间已到")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["local", "host", "worker"])
    p.add_argument("work", type=Path)
    p.add_argument("--out", type=Path)
    p.add_argument("--port", type=int, default=18763)
    p.add_argument("--name", default="worker"+secrets.token_hex(3))
    p.add_argument("--seconds", type=int, default=300)
    p.add_argument("--codex",action="store_true",help="Opt in to Astra analysis of numeric diagnostics")
    args = p.parse_args()
    survey = Survey(args.work)
    key = secrets.token_urlsafe(32) if args.mode == "local" else os.environ.get("DGZX_TOKEN","")
    if len(key) < 24 or not key.isascii():
        p.error("host 和 worker 需设置相同的随机 DGZX_TOKEN，至少 24 位 ASCII")
    deadline = time.monotonic()+args.seconds
    if args.mode == "worker":
        client(survey,key,args.port,args.name,deadline,args.codex)
    else:
        if not args.out:
            p.error("需用 --out 指定新目录")
        args.out.mkdir(parents=True,exist_ok=False)
        broker = Broker(survey, args.out)
        server = serve(broker,key,0 if args.mode=="local" else args.port)
        try:
            if args.mode == "local":
                with concurrent.futures.ThreadPoolExecutor(3) as pool:
                    futures = [pool.submit(client,survey,key,server.server_port,"worker"+str(i),deadline,args.codex) for i in range(3)]
                    for f in futures:
                        f.result()
            elif not broker.done.wait(args.seconds):
                raise TimeoutError("等待工作端超时")
            if broker.failed or not broker.done.is_set():
                raise RuntimeError("任务重试次数耗尽或未完成")
            if args.mode == "host":
                time.sleep(1)
        finally:
            server.shutdown()
            server.server_close()
