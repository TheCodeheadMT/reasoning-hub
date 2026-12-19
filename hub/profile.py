"""hub-profile: choose which models are loaded on mimir's GPU.

    hub-profile status
    hub-profile download gemma-4-12b     fetch a model's files to /models
    hub-profile pair gemma-4-12b         the fast model and one lab model
    hub-profile router gemma-4-12b       one lab model, with Open-Jev on the GPU
    hub-profile solo qwen3.8-27b         one large model

GPU sharing does not limit memory, so nothing but this command keeps two large models apart.
It unloads everything, waits for the memory to clear, then loads one model at a time.
Needs only Python and kubectl. Models describe themselves in annotations on their Deployments.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

LLM, HUB, GPU = "llm", "reasoning-hub", "nvidia.com/gpu"
EMPTY_GPU_GIB = 1.0

DOWNLOAD = """
import os, shutil, subprocess, sys
repo, revision, target, size = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
disk = shutil.disk_usage("/models")
if disk.free - size * 2**30 < disk.total * 0.20:
    sys.exit("stopped: this download would leave less than 20% of the disk free")
subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--target", "/tmp/lib", "huggingface_hub>=1,<2"],
               check=True)
sys.path.insert(0, "/tmp/lib")
from huggingface_hub import snapshot_download
snapshot_download(repo, revision=revision, local_dir=target)
print("done:", target, "free GiB:", round(shutil.disk_usage("/models").free / 2**30))
"""


class ProfileError(Exception):
    pass


class Kubectl:
    def __init__(self, context: str):
        self.base = ["kubectl", "--context", context, "--request-timeout=30s"]

    def run(self, *args: str, stdin: str | None = None) -> str:
        done = subprocess.run([*self.base, *args], input=stdin, capture_output=True, text=True, encoding="utf-8")
        if done.returncode:
            raise ProfileError(f"kubectl {' '.join(args[:4])} failed: {done.stderr.strip()[:500]}")
        return done.stdout

    def get(self, *args: str) -> dict:
        return json.loads(self.run("get", *args, "-o", "json"))


def wants_gpu(deployment: dict) -> bool:
    containers = deployment["spec"]["template"]["spec"]["containers"]
    return any(int(c.get("resources", {}).get("limits", {}).get(GPU, 0)) for c in containers)


class Switcher:
    def __init__(self, kube, sleep=time.sleep, clock=time.monotonic, say=print):
        self.kube, self.sleep, self.clock, self.say = kube, sleep, clock, say
        self.deployments = {}
        for namespace in (LLM, HUB):
            for item in kube.get("deployments", "-n", namespace)["items"]:
                self.deployments[(namespace, item["metadata"]["name"])] = item
        self.models = {}
        for key, item in self.deployments.items():
            name = item["metadata"].get("annotations", {}).get("hub.lan/model")
            if name:
                self.models[name] = {"key": key, "role": item["metadata"]["labels"]["hub.lan/role"],
                                     "notes": item["metadata"]["annotations"]}
        self.gpu_users = [key for key, item in self.deployments.items() if wants_gpu(item)]

    # Reading the cluster

    def slots(self) -> int:
        return int(self.kube.get("node", "mimir")["status"]["allocatable"].get(GPU, 0))

    def gpu_memory_gib(self) -> float:
        pods = self.kube.get("pods", "-n", "gpu-operator", "-l", "app=nvidia-dcgm-exporter")["items"]
        if not pods:
            raise ProfileError("cannot read GPU memory: the DCGM exporter is not running")
        text = self.kube.run("get", "--raw", f"/api/v1/namespaces/gpu-operator/pods/"
                                             f"{pods[0]['metadata']['name']}:9400/proxy/metrics")
        used = re.findall(r"^DCGM_FI_DEV_FB_USED_BYTES\{.*\}\s+(\S+)$", text, re.M)
        if not used:
            raise ProfileError("cannot read GPU memory: the metric is missing")
        return max(float(value) for value in used) / 2**30

    def pods(self, key) -> list[dict]:
        labels = self.deployments[key]["spec"]["selector"]["matchLabels"]
        selector = ",".join(f"{k}={v}" for k, v in labels.items())
        return self.kube.get("pods", "-n", key[0], "-l", selector)["items"]

    def active_pods(self, key) -> list[dict]:
        """Pods that hold or could soon hold the GPU. Old failed pods can linger and do not count."""
        return [p for p in self.pods(key) if p["status"].get("phase") not in ("Failed", "Succeeded")]

    # Changing the cluster

    def scale(self, key, replicas: int):
        self.kube.run("scale", "-n", key[0], f"deployment/{key[1]}", f"--replicas={replicas}")

    def wait(self, what: str, ready, seconds: int):
        end = self.clock() + seconds
        while not ready():
            if self.clock() > end:
                raise ProfileError(f"timed out after {seconds // 60} min waiting for {what}")
            self.sleep(5)

    def unload_all(self):
        self.say("Unloading every GPU model")
        for key in self.gpu_users:
            self.scale(key, 0)
        self.wait("old models to stop", lambda: not any(self.active_pods(key) for key in self.gpu_users), 300)
        # The reading lags by up to 30 s, but a late reading is too high, never too low.
        self.wait("GPU memory to clear", lambda: self.gpu_memory_gib() < EMPTY_GPU_GIB, 180)

    def load(self, key, minutes: int = 15):
        namespace, name = key
        self.say(f"Loading {name}")
        self.scale(key, 1)

        def ready():
            if self.kube.get("deployment", name, "-n", namespace)["status"].get("readyReplicas", 0) >= 1:
                return True
            for pod in self.active_pods(key):
                if any(c.get("restartCount", 0) for c in pod["status"].get("containerStatuses", [])):
                    raise ProfileError(f"{name} crashed while starting")
            return False

        started = self.clock()
        try:
            self.wait(f"{name} to be ready", ready, minutes * 60)
        except ProfileError as error:
            logs = self.last_logs(key)
            self.scale(key, 0)
            raise ProfileError(f"{error}. It has been unloaded. Last log lines:\n{logs}") from None
        self.say(f"  ready after {self.clock() - started:.0f} s")

    def last_logs(self, key) -> str:
        for previous in (["--previous"], []):
            try:
                text = self.kube.run("logs", "-n", key[0], f"deployment/{key[1]}", "--tail=15", *previous)
            except ProfileError:
                continue
            if text.strip():
                return text
        return "(none)"

    # Commands

    def model(self, name: str, role: str) -> tuple:
        found = self.models.get(name)
        if not found or found["role"] != role:
            choices = sorted(n for n, m in self.models.items() if m["role"] == role)
            raise ProfileError(f"{name} is not a {role} model. Choose from: {', '.join(choices) or 'none deployed'}")
        return found["key"]

    def switch(self, profile: str, name: str):
        jev_cpu, jev_gpu = (HUB, "jev"), (HUB, "jev-gpu")
        # Check everything before touching the models that are running now.
        targets = [self.model(name, "solo" if profile == "solo" else "lab")]
        if profile == "pair":
            fast = [m["key"] for m in self.models.values() if m["role"] == "fast"]
            if len(fast) != 1:
                raise ProfileError(f"expected one fast model, found {len(fast)}")
            targets = fast + targets
        if profile == "router":
            if jev_gpu not in self.deployments:
                raise ProfileError("the jev-gpu Deployment does not exist")
            targets.append(jev_gpu)
        if self.slots() < len(targets):
            raise ProfileError(f"{profile} needs {len(targets)} GPU slots but mimir offers {self.slots()}. "
                               "Turn on GPU sharing first.")
        self.unload_all()
        if jev_cpu in self.deployments:
            self.scale(jev_cpu, 0 if profile == "router" else 1)
        for key in targets:
            self.load(key)
        if profile != "router" and jev_cpu in self.deployments:
            self.load(jev_cpu, minutes=10)
        self.say(f"Profile {profile} is ready.")
        if profile != "solo":
            self.say("Open WebUI and hello-llm use qwen3.8-27b, so they will not work until: "
                     "hub-profile solo qwen3.8-27b")

    def status(self):
        self.say(f"GPU: {self.gpu_memory_gib():.1f} GiB in use, {self.slots()} slot(s)")
        names = {m["key"]: n for n, m in self.models.items()}
        for key in sorted(set(self.gpu_users) | ({(HUB, "jev")} & self.deployments.keys())):
            item = self.deployments[key]
            want, have = item["spec"].get("replicas", 1), item["status"].get("readyReplicas", 0)
            state = "loaded" if have else "starting or failing" if want else "off"
            self.say(f"  {names.get(key, key[1]):<14} {state}")

    def download(self, name: str):
        notes = self.models.get(name, {}).get("notes", {})
        if "hub.lan/repo" not in notes:
            choices = sorted(n for n, m in self.models.items() if "hub.lan/repo" in m["notes"])
            raise ProfileError(f"no download is defined for {name}. Choose from: {', '.join(choices) or 'none'}")
        job = "download-" + re.sub(r"[^a-z0-9]+", "-", name)
        self.kube.run("delete", "job", job, "-n", LLM, "--ignore-not-found", "--wait=true")
        self.kube.run("create", "-f", "-", stdin=json.dumps(download_job(job, name, notes)))
        self.say(f"Downloading {notes['hub.lan/repo']} ({notes['hub.lan/size-gib']} GiB)")

        def finished():
            status = self.kube.get("job", job, "-n", LLM)["status"]
            if status.get("failed"):
                logs = self.kube.run("logs", "-n", LLM, f"job/{job}", "--tail=15")
                raise ProfileError(f"the download failed:\n{logs}")
            return bool(status.get("succeeded"))

        self.wait("the download", finished, 2 * 3600)
        self.say(self.kube.run("logs", "-n", LLM, f"job/{job}", "--tail=1").strip())


def download_job(job: str, name: str, notes: dict) -> dict:
    return {
        "apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": job, "namespace": LLM},
        "spec": {"backoffLimit": 0, "ttlSecondsAfterFinished": 3600, "template": {"spec": {
            "restartPolicy": "Never", "automountServiceAccountToken": False, "enableServiceLinks": False,
            # /models belongs to uid 1000 on mimir.
            "securityContext": {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000},
            "containers": [{
                "name": "download", "image": "python:3.12-slim",
                "command": ["python", "-c", DOWNLOAD, notes["hub.lan/repo"], notes["hub.lan/revision"],
                            f"/models/{name}", notes["hub.lan/size-gib"]],
                "env": [{"name": "HOME", "value": "/tmp"}, {"name": "HF_HUB_DISABLE_TELEMETRY", "value": "1"},
                        {"name": "PYTHONUNBUFFERED", "value": "1"}],
                "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                "volumeMounts": [{"name": "models", "mountPath": "/models"}]}],
            "volumes": [{"name": "models", "hostPath": {"path": "/models", "type": "Directory"}}]}}}}


def main() -> int:
    parser = argparse.ArgumentParser(prog="hub-profile", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["status", "download", "pair", "router", "solo"])
    parser.add_argument("model", nargs="?")
    parser.add_argument("--context", default=os.environ.get("HUB_CONTEXT", "mimir"), help="kubectl context")
    args = parser.parse_args()
    if (args.model is None) != (args.command == "status"):
        parser.error("status takes no model" if args.command == "status" else f"{args.command} needs a model name")
    try:
        switcher = Switcher(Kubectl(args.context))
        if args.command == "status":
            switcher.status()
        elif args.command == "download":
            switcher.download(args.model)
        else:
            switcher.switch(args.command, args.model)
    except ProfileError as error:
        print(f"hub-profile: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
