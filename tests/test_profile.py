"""hub-profile against a fake cluster that fails the test if two models could ever collide."""

import json
import re

import pytest

from hub.profile import GPU, HUB, LLM, ProfileError, Switcher

SIZES = {"vllm-fast": 6.5, "vllm-lab-qwen9b": 13.2, "vllm-lab-gemma12b": 13.2, "vllm-qwen": 22.0,
         "ollama": 8.0, "jev-gpu": 7.0}


def deployment(name, model=None, role=None, gpu=True, replicas=0):
    meta = {"name": name, "labels": {}, "annotations": {}}
    if model:
        meta["labels"]["hub.lan/role"] = role
        meta["annotations"] = {"hub.lan/model": model, "hub.lan/repo": "org/" + model, "hub.lan/revision": "abc",
                               "hub.lan/size-gib": "4"}
    limits = {GPU: 1} if gpu else {}
    return {"metadata": meta, "status": {}, "spec": {
        "replicas": replicas, "selector": {"matchLabels": {"app": name}},
        "template": {"spec": {"containers": [{"resources": {"limits": limits}}]}}}}


class Cluster:
    """Pods take 10 s to stop, memory readings lag 30 s, models take 60 s to load."""

    def __init__(self, slots=3, loaded="vllm-qwen", crash=None):
        self.now, self.slots, self.crash, self.calls, self.peak = 0.0, slots, crash, [], 0.0
        self.items = {LLM: [deployment("vllm-fast", "qwen3.5-4b", "fast"),
                            deployment("vllm-lab-qwen9b", "qwen3.5-9b", "lab"),
                            deployment("vllm-lab-gemma12b", "gemma-4-12b", "lab"),
                            deployment("vllm-qwen", "qwen3.8-27b", "solo"), deployment("ollama"),
                            deployment("open-webui", gpu=False)],
                      HUB: [deployment("jev", gpu=False, replicas=1), deployment("jev-gpu"),
                            deployment("hub", gpu=False, replicas=1)]}
        self.started = {"jev": -999.0, "hub": -999.0, "open-webui": -999.0}
        self.stopped, self.history = {}, []
        if loaded:
            self.started[loaded] = -999.0
        self.job_failed = False

    def holding(self, at):
        used = sum(SIZES.get(n, 0) for n in self.started)
        return used + sum(SIZES.get(n, 0) for n, t in self.stopped.items() if at - t < 10)

    def sleep(self, seconds):
        self.history.append((self.now, self.holding(self.now)))
        self.now += seconds

    def check(self):
        self.peak = max(self.peak, self.holding(self.now))
        assert self.holding(self.now) <= 24, f"GPU over-committed: {sorted(self.started)}"

    def pods(self, name):
        found = [{"metadata": {"name": name + "-old"}, "status": {"phase": "Failed"}}]
        if name in self.started:
            crashed = name == self.crash and self.now - self.started[name] > 20
            found.append({"metadata": {"name": name + "-x"}, "status": {
                "phase": "Running", "containerStatuses": [{"restartCount": int(crashed)}]}})
        elif self.now - self.stopped.get(name, -999) < 10:
            found.append({"metadata": {"name": name + "-y"}, "status": {"phase": "Running"}})
        return found

    def get(self, kind, *args):
        if kind == "deployments":
            return {"items": self.items[args[1]]}
        if kind == "node":
            return {"status": {"allocatable": {GPU: str(self.slots)}}}
        if kind == "pods" and args[1] == "gpu-operator":
            return {"items": [{"metadata": {"name": "dcgm"}}]}
        if kind == "pods":
            return {"items": self.pods(args[3].removeprefix("app="))}
        if kind == "deployment":
            up = args[0] in self.started and args[0] != self.crash and self.now - self.started[args[0]] >= 60
            return {"status": {"readyReplicas": 1} if up else {}}
        if kind == "job":
            return {"status": {"failed": 1} if self.job_failed else {"succeeded": 1}}
        raise AssertionError(kind)

    def run(self, *args, stdin=None):
        self.calls.append(args)
        if args[0] == "scale":
            name, want = args[3].removeprefix("deployment/"), int(args[4].removeprefix("--replicas="))
            if want and name not in self.started:
                self.started[name] = self.now
            elif not want and name in self.started:
                del self.started[name]
                self.stopped[name] = self.now
            self.check()
            return ""
        if args[:2] == ("get", "--raw"):
            lagged = [used for at, used in self.history if at <= self.now - 30]
            used = lagged[-1] if lagged else self.holding(-1) if not self.history else self.history[0][1]
            return f'DCGM_FI_DEV_FB_USED_BYTES{{gpu="0"}} {used * 2**30:e}\n'
        if args[0] == "logs":
            return "torch.OutOfMemoryError: example\n"
        if args[0] == "create":
            self.job = json.loads(stdin)
        return ""


def switcher(cluster):
    lines = []
    return Switcher(cluster, sleep=cluster.sleep, clock=lambda: cluster.now, say=lines.append), lines


def on_gpu(cluster):
    return {n for n in cluster.started if n in SIZES}


@pytest.mark.parametrize("profile,model,expected,jev_on_cpu", [
    ("pair", "gemma-4-12b", {"vllm-fast", "vllm-lab-gemma12b"}, True),
    ("pair", "qwen3.5-9b", {"vllm-fast", "vllm-lab-qwen9b"}, True),
    ("router", "qwen3.5-9b", {"vllm-lab-qwen9b", "jev-gpu"}, False),
    ("solo", "qwen3.8-27b", {"vllm-qwen"}, True),
])
@pytest.mark.parametrize("before", ["vllm-qwen", "ollama", None])
def test_each_switch_ends_right_and_never_overfills(profile, model, expected, jev_on_cpu, before):
    cluster = Cluster(loaded=before)
    switcher(cluster)[0].switch(profile, model)
    assert on_gpu(cluster) == expected
    assert ("jev" in cluster.started) == jev_on_cpu
    assert "hub" in cluster.started and "open-webui" in cluster.started


def test_profiles_can_follow_each_other():
    cluster = Cluster()
    for profile, model in [("pair", "gemma-4-12b"), ("router", "qwen3.5-9b"), ("solo", "qwen3.8-27b")] * 3:
        switcher(cluster)[0].switch(profile, model)
    assert on_gpu(cluster) == {"vllm-qwen"}


@pytest.mark.parametrize("profile,model,slots,message", [
    ("pair", "gemma-4-12b", 1, "GPU sharing"),
    ("pair", "qwen3.8-27b", 3, "Choose from: gemma-4-12b, qwen3.5-9b"),
    ("solo", "nonsense", 3, "Choose from: qwen3.8-27b"),
])
def test_mistakes_change_nothing(profile, model, slots, message):
    cluster = Cluster(slots=slots)
    with pytest.raises(ProfileError, match=re.escape(message)):
        switcher(cluster)[0].switch(profile, model)
    assert not cluster.calls


def test_a_crashing_model_is_unloaded_and_explained():
    cluster = Cluster(crash="vllm-lab-gemma12b")
    with pytest.raises(ProfileError, match="crashed while starting(.|\n)*OutOfMemoryError"):
        switcher(cluster)[0].switch("pair", "gemma-4-12b")
    assert "vllm-lab-gemma12b" not in cluster.started


def test_memory_that_never_clears_stops_the_switch():
    cluster = Cluster()
    tool = switcher(cluster)[0]
    tool.gpu_memory_gib = lambda: 9.0
    with pytest.raises(ProfileError, match="GPU memory to clear"):
        tool.switch("pair", "gemma-4-12b")
    assert not on_gpu(cluster)


def test_status_and_download():
    cluster = Cluster()
    tool, lines = switcher(cluster)
    tool.status()
    assert "22.0 GiB in use, 3 slot(s)" in lines[0]
    tool.download("gemma-4-12b")
    pod = cluster.job["spec"]["template"]["spec"]
    assert pod["containers"][0]["command"][3:] == ["org/gemma-4-12b", "abc", "/models/gemma-4-12b", "4"]
    assert pod["securityContext"]["runAsUser"] == 1000
    with pytest.raises(ProfileError, match="no download is defined"):
        tool.download("nope")
    cluster.job_failed = True
    with pytest.raises(ProfileError, match="download failed"):
        tool.download("gemma-4-12b")
