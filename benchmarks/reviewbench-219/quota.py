"""Read only rate-limit windows via the signed-in Codex CLI."""
import json
import subprocess
import threading

def read_quota(timeout=30):
    proc = subprocess.Popen(["codex", "app-server", "--listen", "stdio://"], text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    def send(message):
        proc.stdin.write(json.dumps(message)+"\n")
        proc.stdin.flush()
    def request(id_, method, params):
        send({"jsonrpc":"2.0","id":id_,"method":method,"params":params})
        for line in proc.stdout:
            message=json.loads(line)
            if message.get("id")==id_:
                if "error" in message:
                    raise RuntimeError("Codex could not read subscription limits")
                return message["result"]
        raise RuntimeError("Codex closed before reporting limits")
    deadline = threading.Timer(timeout, proc.kill)
    deadline.start()
    try:
        request(1,"initialize",{"clientInfo":{"name":"assay_reviewbench","version":"1"},"capabilities":{}})
        send({"jsonrpc":"2.0","method":"initialized","params":{}})
        result=request(2,"account/rateLimits/read",{})
        return result["rateLimits"]
    finally:
        deadline.cancel()
        proc.kill()
        proc.wait()
        proc.stdin.close()
        proc.stdout.close()

if __name__ == "__main__":
    quota=read_quota()
    print(json.dumps({k:quota.get(k) for k in ("primary","secondary","planType","limitId")}))
