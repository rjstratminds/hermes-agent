#!/usr/bin/env python3
"""Derive an operator dashboard composition; never mutate the requester tree."""
from __future__ import annotations
import argparse,hashlib,json,shutil,subprocess
from pathlib import Path

UPSTREAM="8fc0374447313e276f6b9a2764bfc750190c966a"
# Each complete-file delta is requester-only. Provider/broker/memory guards remain.
OWNER_FILES=("agent/turn_facade.py","agent/turn_context.py","agent/turn_request_assembly.py",
 "agent/tool_executor.py","tools/environments/docker.py","gateway/run_inbound.py",
 "gateway/run_bootstrap.py","gateway/run_shutdown.py","gateway/run_turn.py","gateway/control_socket.py")

def derive(*, source: Path, out: Path, repo: Path, source_commit: str) -> dict:
    if out.exists(): raise FileExistsError(out)
    source=source.resolve();out=out.resolve();repo=repo.resolve()
    overrides=[]
    for rel in OWNER_FILES:
        expected=subprocess.check_output(["git","-C",str(repo),"show",f"{source_commit}:{rel}"])
        current=(source/rel).read_bytes()
        if current!=expected:raise ValueError("source differs from committed requester composition: "+rel)
        replacement=subprocess.check_output(["git","-C",str(repo),"show",f"{UPSTREAM}:{rel}"])
        overrides.append({"path":rel,"requester_sha256":hashlib.sha256(expected).hexdigest(),
                          "dashboard_sha256":hashlib.sha256(replacement).hexdigest(),"replacement":replacement})
    shutil.copytree(source,out,symlinks=True)
    for item in overrides:
        p=out/item["path"];p.chmod(p.stat().st_mode|0o200);p.write_bytes(item.pop("replacement"))
    result={"schema":"hermes-0234-operator-dashboard-variant-v1","source_commit":source_commit,
            "upstream_commit":UPSTREAM,"overrides":overrides,
            "requester_worker_plugin_enabled":False,"activation_authorized_by_this_file":False}
    (out/"dashboard-variant.json").write_text(json.dumps(result,sort_keys=True,indent=2)+"\n")
    return result

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for arg in ("source","out","repo","source-commit"):p.add_argument("--"+arg,required=True)
    a=p.parse_args();result=derive(source=Path(a.source),out=Path(a.out),repo=Path(a.repo),source_commit=a.source_commit)
    print(json.dumps({"schema":result["schema"],"source_commit":a.source_commit,"overrides":len(result["overrides"]),"out":a.out}))
if __name__=="__main__":main()
