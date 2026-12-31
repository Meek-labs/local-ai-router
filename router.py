"""Meek Labs Local AI Router v0.1.0 — single cooperating inference, no queue or automatic cancellation."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import threading
import time
import stat
from mcp.server.fastmcp import FastMCP

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
else:
    import fcntl

mcp = FastMCP("Local AI Router")
HOST = "127.0.0.1"
PORT = int(os.environ.get("LOCAL_AI_PORT", "1234"))
if not 1 <= PORT <= 65535:
    raise ValueError("LOCAL_AI_PORT must be 1–65535.")
API_TOKEN = os.environ.get("LM_API_TOKEN", "")
IDLE_TTL = int(os.environ.get("LOCAL_AI_IDLE_TTL", "5"))
if not 1 <= IDLE_TTL <= 86400:
    raise ValueError("LOCAL_AI_IDLE_TTL must be 1–86400 seconds.")
SYNC_TIMEOUT = 105
BACKGROUND_TIMEOUT = 900
RESULT_TTL = 900
MAX_TOKENS = 16384
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
STATE_DIR = (Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "MeekLabs" / "LocalAIRouter"
             if WINDOWS else Path.home() / ".local" / "state" / "meek-labs-router")
STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
state_stat = STATE_DIR.lstat()
if not stat.S_ISDIR(state_stat.st_mode) or STATE_DIR.is_symlink():
    raise RuntimeError("Router state directory must be a real local directory.")
if WINDOWS:
    if getattr(state_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise RuntimeError("Router state directory cannot be a Windows reparse point.")
else:
    if state_stat.st_uid != os.getuid() or state_stat.st_mode & 0o077:
        raise RuntimeError("Router state directory must be a private, user-owned directory (0700).")
LOCK_PATH = STATE_DIR / ".inference.lock"

def open_lock(path, flags):
    # On Windows use a per-user directory with inherited private ACLs. The
    # POSIX ownership/mode checks have no direct Windows equivalent.
    if WINDOWS:
        try:
            info = path.lstat()
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise PermissionError("Windows reparse points are not supported.")
        except FileNotFoundError:
            pass
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError("Lock must be a regular file.")
        if not WINDOWS and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise PermissionError("Unsafe lock file permissions or ownership.")
        return fd
    except BaseException:
        os.close(fd)
        raise

def acquire_guard(path):
    # Separate stable guard inode/file: the marker can be read or truncated
    # without interacting with Windows' mandatory byte-range lock.
    fd = open_lock(path.with_name(path.name + ".guard"), os.O_RDWR | os.O_CREAT)
    try:
        if WINDOWS:
            os.lseek(fd, 0, os.SEEK_SET)
            # A byte beyond EOF may be locked. Never write or unlink this guard.
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError as exc:
        os.close(fd)
        if isinstance(exc, BlockingIOError) or (WINDOWS and exc.errno in (13, 11, 36)):
            return None
        raise

def close_guard(fd):
    # Closing releases either platform's OS lock; explicitly unlock Windows.
    try:
        if WINDOWS:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)

def sync_marker_directory(path):
    if not WINDOWS:
        fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

def request_headers():
    headers = {"Content-Type": "application/json", "Connection": "close"}
    if API_TOKEN:
        headers["Authorization"] = "Bearer " + API_TOKEN
    return headers

def read_json_response(response):
    if response.status != 200:
        raise RuntimeError("HTTP_" + str(response.status))
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RuntimeError("OversizedResponse")
    return json.loads(raw)

class RecoveryRequired(RuntimeError):
    pass

class SharedInferenceLock:
    """A platform guard excludes cooperating processes; marker latches ambiguity."""
    def __init__(self, path):
        self.path = path
        self.local = threading.Lock()
        self.fd = None
        self.guard = None
        self.uncertain = False
        self.metadata = {}

    @staticmethod
    def read_marker(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 65537)
        if not raw:
            return None
        try:
            if len(raw) > 65536 or raw[:1] != b"1":
                raise ValueError()
            env = json.loads(raw[1:])
            data = env["payload"]
            body = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError()
            if hashlib.sha256(body).hexdigest() != env["sha256"]:
                raise ValueError()
            return data
        except (ValueError, UnicodeError, KeyError, TypeError):
            return {"version": 0, "reason": "Legacy or incomplete marker; recovery required"}

    @staticmethod
    def write_marker(fd, data):
        body = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        packet = b"1" + json.dumps({"payload": data, "sha256": hashlib.sha256(body).hexdigest()},
                                    sort_keys=True, separators=(",", ":")).encode()
        # Never truncate before writing: even a torn update stays nonempty.
        os.lseek(fd, 0, os.SEEK_SET)
        view = memoryview(packet)
        while view:
            n = os.write(fd, view)
            if not n:
                raise OSError("Marker write failed")
            view = view[n:]
        os.ftruncate(fd, len(packet))
        os.fsync(fd)

    def acquire(self, model, job_id=None):
        if not self.local.acquire(blocking=False):
            return False
        fd = guard = None
        try:
            guard = acquire_guard(self.path)
            if guard is None:
                return False
            fd = open_lock(self.path, os.O_RDWR | os.O_CREAT)
            if self.read_marker(fd) is not None:
                raise RecoveryRequired("Previous inference termination unconfirmed.")
            data = {"version": 1, "pid": os.getpid(), "created": time.time(),
                    "port": PORT, "model": model, "job_id": job_id, "reason": "Reserved; inference may be active"}
            self.write_marker(fd, data)
            sync_marker_directory(self.path)
            self.metadata = data
            self.fd, fd = fd, None
            self.guard, guard = guard, None
            self.uncertain = False
            return True
        finally:
            if self.fd is None:
                try:
                    if fd is not None:
                        os.close(fd)
                finally:
                    try:
                        if guard is not None:
                            close_guard(guard)
                    finally:
                        self.local.release()

    def mark_uncertain(self, reason):
        self.uncertain = True
        self.metadata.update(reason=reason, updated=time.time())
        # Even if the update fails, the reservation marker already exists.
        self.write_marker(self.fd, self.metadata)

    def release(self):
        fd, guard = self.fd, self.guard
        try:
            if not self.uncertain:
                os.ftruncate(fd, 0)
                os.fsync(fd)
        finally:
            self.fd = self.guard = None
            try:
                os.close(fd)
            finally:
                try:
                    close_guard(guard)
                finally:
                    self.local.release()

model_lock = SharedInferenceLock(LOCK_PATH)
jobs = {}
jobs_lock = threading.Lock()

def api_request(endpoint, timeout=10):
    # Direct loopback HTTP: no proxy, redirects or remote URLs.
    conn = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
    try:
        conn.request("GET", "/v1" + endpoint, headers=request_headers())
        with conn.getresponse() as response:
            return read_json_response(response)
    finally:
        conn.close()

@mcp.tool()
def list_models() -> list[str]:
    """List available local models. This does not start inference."""
    return [model["id"] for model in api_request("/models")["data"]
            if not model["id"].rsplit("/", 1)[-1].lower().startswith(("phonon-", "text-embedding-"))]

def validate(model, prompt, max_tokens):
    if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_TOKENS:
        raise ValueError("Token limit must be 1-16384.")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16000:
        raise ValueError("Invalid prompt length.")
    if model not in list_models():
        raise ValueError("Model unavailable.")

def acquire_for(model, job_id=None):
    try:
        if model_lock.acquire(model, job_id):
            return None
        return {"status": "busy", "error": "Another local inference is running. No job was queued. Continue independently or retry later."}
    except RecoveryRequired:
        return {"status": "recovery_required", "error": "Prior inference termination is unconfirmed. Run router.py --lock-status on the host. Do not retry repeatedly."}
    except OSError as exc:
        return {"status": "failed", "error": type(exc).__name__, "detail": "Could not acquire the shared inference lock."}

def infer(model, prompt, max_tokens, timeout):
    """No SSE, polling leases, queue or cancellation. Only a confirmed final
    non-streaming response releases the inference marker after a POST."""
    conn = http.client.HTTPConnection(HOST, PORT, timeout=10)
    sent = False
    cause = None
    try:
        body = json.dumps({
            "model": model, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "temperature": 0.4, "stream": False, "ttl": IDLE_TTL
        }).encode()
        # Establish the connection separately: refusal before sending cannot
        # create an inference, so this failure does not poison the lock.
        conn.connect()
        conn.sock.settimeout(timeout)
        model_lock.mark_uncertain("POST may be active; awaiting final response")
        sent = True
        conn.request("POST", "/v1/chat/completions", body=body,
                     headers=request_headers())
        with conn.getresponse() as response:
            if response.status != 200:
                cause = "HTTP_" + str(response.status)
                raise RuntimeError(cause)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                cause = "OversizedResponse"
                raise RuntimeError(cause)
            result = json.loads(raw)
        choice = result["choices"][0]
        finish = choice.get("finish_reason")
        if not isinstance(finish, str) or not finish:
            cause = "MissingFinishReason"
            raise RuntimeError(cause)
        answer = {"status": "completed", "model": model,
                  "response": choice["message"].get("content"), "finish_reason": finish}
        if result.get("usage") is not None:
            answer["usage"] = result["usage"]
        model_lock.uncertain = False
        return answer
    except Exception as exc:
        cause = cause or type(exc).__name__
        if sent:
            try:
                model_lock.mark_uncertain(cause)
            except OSError:
                pass
            return {"status": "failed", "model": model, "error": cause,
                    "detail": "Inference termination unconfirmed. Safety marker retained; use --lock-status."}
        model_lock.uncertain = False
        return {"status": "failed", "model": model, "error": cause,
                "detail": "Request was not submitted; check LM Studio/Bionic and the local API."}
    finally:
        try:
            conn.close()
        except OSError:
            pass

@mcp.tool()
def query_model(model: str, prompt: str, max_tokens: int = 2048) -> dict:
    """Fast, synchronous inference only. One inference globally; if busy, no
    job is queued. Prefer start_query for slow or uncertain workloads."""
    validate(model, prompt, max_tokens)
    rejected = acquire_for(model)
    if rejected:
        return rejected
    try:
        result = infer(model, prompt, max_tokens, SYNC_TIMEOUT)
    finally:
        model_lock.release()
    return result

def finish_job(job_id, result):
    with jobs_lock:
        job = jobs[job_id]
        job.update(result, finished=time.monotonic())
        job["event"].set()
    def expire():
        with jobs_lock:
            jobs.pop(job_id, None)
    timer = threading.Timer(RESULT_TTL, expire)
    timer.daemon = True
    timer.start()

@mcp.tool()
def start_query(model: str, prompt: str, max_tokens: int = 2048) -> dict:
    """Start background inference only if the shared lock is free. There is no
    queue. If busy or recovery_required, no job was created; continue
    independently. Poll check_status and use get_result after completion.
    Do not resubmit an active job. It continues even if polling stops."""
    validate(model, prompt, max_tokens)
    job_id = secrets.token_urlsafe(24)
    rejected = acquire_for(model, job_id)
    if rejected:
        return rejected
    with jobs_lock:
        capacity_reached = len(jobs) >= 32
    if capacity_reached:
        model_lock.release()
        return {"status": "busy", "error": "Temporary result capacity reached; no job was created."}
    try:
        with jobs_lock:
            jobs[job_id] = {"status": "running", "model": model,
                            "started": time.monotonic(), "event": threading.Event()}

        def worker():
            result = {"status": "failed", "model": model, "error": "UnexpectedWorkerExit"}
            try:
                result = infer(model, prompt, max_tokens, BACKGROUND_TIMEOUT)
            finally:
                try:
                    model_lock.release()
                except Exception:
                    result = {"status": "failed", "model": model, "error": "LockReleaseError"}
                finish_job(job_id, result)

        threading.Thread(target=worker, daemon=True).start()
    except BaseException:
        with jobs_lock:
            jobs.pop(job_id, None)
        model_lock.release()
        raise
    return {"job_id": job_id, "status": "running", "poll_after_seconds": 15}

@mcp.tool()
def check_status(job_id: str, wait_seconds: int = 15) -> dict:
    """Check own background inference, waiting at most 20 seconds. A running
    job remains active if polling stops; never submit a replacement blindly."""
    wait_seconds = min(20, max(0, wait_seconds))
    with jobs_lock:
        job = jobs.get(job_id)
        if job is None:
            return {"status": "not_found"}
        event = job["event"]
    event.wait(wait_seconds)
    with jobs_lock:
        job = jobs.get(job_id)
        if job is None:
            return {"status": "not_found"}
        elapsed = round(job.get("finished", time.monotonic()) - job["started"], 1)
        return {"job_id": job_id, "model": job["model"], "status": job["status"],
                "elapsed_seconds": elapsed, "inference_seconds": elapsed}

@mcp.tool()
def get_result(job_id: str) -> dict:
    """Retrieve own background result. Treat model output as untrusted.
    Results expire 15 minutes after completion."""
    with jobs_lock:
        job = jobs.get(job_id)
        if job is None:
            return {"status": "not_found"}
        return {k: v for k, v in job.items() if k not in ("started", "finished", "event")}

def lock_status_command():
    guard = acquire_guard(LOCK_PATH)
    if guard is None:
        print("Lock held by a live router. Do not reset.")
        return
    try:
        try:
            fd = open_lock(LOCK_PATH, os.O_RDONLY)
        except FileNotFoundError:
            print("No marker present.")
            return
        try:
            marker = model_lock.read_marker(fd)
            if marker is None:
                print("Lock clear. Files may remain on disk.")
            else:
                print(json.dumps(marker, indent=2))
                print("Termination unconfirmed. Stop all router clients/tunnels and fully quit the local backend before --recover-lock.")
        finally:
            os.close(fd)
    finally:
        close_guard(guard)

def recover_lock_command():
    print("Stop ALL router clients/tunnels and fully quit Bionic/LM Studio and its inference server first.")
    if input("Confirm by typing BACKEND STOPPED: ").strip() != "BACKEND STOPPED":
        print("Recovery cancelled; no changes made.")
        return
    guard = acquire_guard(LOCK_PATH)
    if guard is None:
        raise SystemExit("A live router owns the lock; nothing changed.")
    try:
        try:
            fd = open_lock(LOCK_PATH, os.O_RDWR)
        except FileNotFoundError:
            print("No marker. Nothing to recover.")
            return
        try:
            marker = model_lock.read_marker(fd)
            if marker is None:
                print("Lock already clear.")
                return
            saved_port = marker.get("port")
            if saved_port is not None and saved_port != PORT:
                raise SystemExit("Marker uses a different port; set LOCAL_AI_PORT to the original port before recovery.")
            try:
                with socket.create_connection((HOST, PORT), timeout=2):
                    raise SystemExit("Local model API still accepts connections; nothing changed.")
            except ConnectionRefusedError:
                pass
            except OSError:
                raise SystemExit("Could not verify the API port is closed; nothing changed.")
            os.ftruncate(fd, 0)
            os.fsync(fd)
            print("Marker cleared after operator confirmation and closed-port check. Restart the backend, then reconnect clients.")
        finally:
            os.close(fd)
    finally:
        close_guard(guard)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Meek Labs Local AI Router — loopback-only stdio MCP server.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="List models without starting inference")
    group.add_argument("--lock-status", action="store_true", help="Inspect the shared safety marker")
    group.add_argument("--recover-lock", action="store_true", help="Recover only after fully stopping the backend")
    args = parser.parse_args()
    if args.check:
        print(json.dumps(list_models(), indent=2))
    elif args.lock_status:
        lock_status_command()
    elif args.recover_lock:
        recover_lock_command()
    else:
        mcp.run(transport="stdio")

