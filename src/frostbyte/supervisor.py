"""Single-window supervisor for AntigravityFrostByte (MITM proxy + Web UI + optional IDE launch).

On Windows, child processes (such as mitmdump) are attached to a Job Object
configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE so closing the single
console window (X button or Ctrl+C) terminates all background processes cleanly.
"""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import signal
import ssl
import subprocess
import sys
from threading import Event, Thread
import time
import urllib.request
import webbrowser
from http.server import ThreadingHTTPServer

from .config import Config
from .dashboard import _is_port_open, make_handler

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_CREATE_NO_WINDOW = 0x08000000
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def create_kill_on_close_job() -> int | None:
    """Create an anonymous Windows Job Object that kills assigned children on handle close."""
    if os.name != "nt":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except Exception:
        return None


def assign_process_to_job(job_handle: int | None, proc: subprocess.Popen[bytes] | subprocess.Popen[str]) -> bool:
    """Assign a child Popen process to the Windows Job Object."""
    if os.name != "nt" or not job_handle:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle:
            return False
        return bool(kernel32.AssignProcessToJobObject(wintypes.HANDLE(job_handle), wintypes.HANDLE(int(proc_handle))))
    except Exception:
        return False


def close_job_handle(job_handle: int | None) -> None:
    if os.name == "nt" and job_handle:
        try:
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(job_handle))
        except Exception:
            pass


def _default_mitm_confdir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "frostbyte" / "mitm"
    return Path.home() / ".local" / "share" / "frostbyte" / "mitm"


def _default_mitm_addon() -> Path:
    return Path(__file__).resolve().parents[2] / "tools" / "mitm" / "frostbyte_mitm_addon.py"


def _default_ide_path() -> Path:
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return local / "Programs" / "Antigravity IDE" / "Antigravity IDE.exe"


def _probe_frostbyte_ui(host: str, port: int, timeout: float = 0.6) -> bool:
    """Return True if an existing FrostByte Web Monitor UI responds on host:port."""
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/metrics", timeout=timeout) as resp:
            if int(getattr(resp, "status", 200) or 200) != 200:
                return False
            data = json.loads(resp.read(4096).decode("utf-8", errors="replace"))
        return isinstance(data, dict) and isinstance(data.get("runtime"), dict) and "mitm_port" in data["runtime"]
    except Exception:
        return False


def _is_process_running(exe_name: str) -> bool:
    if os.name != "nt":
        return False
    try:
        res = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {exe_name}"],
            capture_output=True,
            text=True,
            creationflags=_CREATE_NO_WINDOW,
            timeout=3,
        )
        return exe_name.lower() in (res.stdout or "").lower()
    except Exception:
        return False


def build_combined_ca_bundle(mitm_dir: Path) -> Path | None:
    """Create a PEM CA bundle combining FrostByte's MITM CA with system root CAs.

    Native clients such as OpenAI's ``codex.exe`` ignore ``NODE_EXTRA_CA_CERTS``
    and read ``CODEX_CA_CERTIFICATE`` / ``SSL_CERT_FILE`` instead, which replace
    the system trust store. Combining system roots with ``mitmproxy-ca-cert.pem``
    keeps both MITM-intercepted and direct/NO_PROXY HTTPS hosts trusted.
    """
    mitm_ca = mitm_dir / "mitmproxy-ca-cert.pem"
    if not mitm_ca.is_file():
        return None
    mitm_pem = mitm_ca.read_text(encoding="utf-8", errors="replace").strip()
    if not mitm_pem:
        return None

    pems: list[str] = [mitm_pem]
    seen: set[str] = {mitm_pem}

    enum_certs = getattr(ssl, "enum_certificates", None)
    der_to_pem = getattr(ssl, "DER_cert_to_PEM_cert", None)
    if callable(enum_certs) and callable(der_to_pem):
        for store in ("ROOT", "CA"):
            try:
                for cert_bytes, enc_type, _trust in enum_certs(store):
                    if enc_type == "x509_asn":
                        pem = der_to_pem(cert_bytes).strip()
                        if pem and pem not in seen:
                            seen.add(pem)
                            pems.append(pem)
            except Exception:
                continue
    else:
        default_ca = ssl.get_default_verify_paths().cafile
        candidates = [
            default_ca,
            "/etc/ssl/certs/ca-certificates.crt",
            "/etc/pki/tls/certs/ca-bundle.crt",
            "/etc/ssl/cert.pem",
        ]
        for cand in candidates:
            if not cand:
                continue
            cand_path = Path(cand)
            if cand_path.is_file():
                try:
                    text = cand_path.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if text:
                    pems.append(text)
                    break

    bundle_path = mitm_dir / "frostbyte-ca-bundle.pem"
    content = "\n".join(pems) + "\n"
    try:
        if bundle_path.is_file() and bundle_path.read_text(encoding="utf-8", errors="replace") == content:
            return bundle_path
    except OSError:
        pass
    bundle_path.write_text(content, encoding="utf-8")
    return bundle_path


def apply_mitm_proxy_env(
    env: dict[str, str],
    *,
    host: str,
    mitm_port: int,
    mitm_dir: Path,
    byom_port: int | None = None,
) -> dict[str, str]:
    """Populate proxy and CA trust environment variables for IDE and Codex child processes."""
    env["HTTPS_PROXY"] = f"http://{host}:{mitm_port}"
    env["HTTP_PROXY"] = f"http://{host}:{mitm_port}"
    no_proxy_hosts = (
        "localhost,127.0.0.1,"
        "github.com,*.github.com,"
        "gitlab.com,*.gitlab.com,"
        "bitbucket.org,*.bitbucket.org"
    )
    existing_no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
    merged_no_proxy = f"{existing_no_proxy},{no_proxy_hosts}" if existing_no_proxy else no_proxy_hosts
    env["NO_PROXY"] = merged_no_proxy
    env["no_proxy"] = merged_no_proxy
    mitm_ca = mitm_dir / "mitmproxy-ca-cert.pem"
    env["NODE_EXTRA_CA_CERTS"] = str(mitm_ca)
    ca_bundle = build_combined_ca_bundle(mitm_dir) or mitm_ca
    env["CODEX_CA_CERTIFICATE"] = str(ca_bundle)
    env["SSL_CERT_FILE"] = str(ca_bundle)
    env["REQUESTS_CA_BUNDLE"] = str(ca_bundle)
    if byom_port:
        from .byom import BYOM_LOCAL_API_KEY
        env.setdefault("GOOGLE_GEMINI_BASE_URL", f"http://{host}:{byom_port}")
        env.setdefault("GEMINI_API_BASE_URL", f"http://{host}:{byom_port}")
        env.setdefault("GEMINI_API_KEY", BYOM_LOCAL_API_KEY)
    return env


def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_supervisor(
    config: Config,
    *,
    host: str = "127.0.0.1",
    ui_port: int = 8787,
    mitm_port: int = 8082,
    byom_port: int = 8788,
    confdir: Path | None = None,
    addon_path: Path | None = None,
    open_browser: bool = True,
    launch_ide: bool = False,
    kill_ide_on_exit: bool = False,
) -> int:
    """Run MITM proxy + BYOM Gateway + Web UI in a single foreground console window."""
    stop_event = Event()
    mitm_dir = confdir or _default_mitm_confdir()
    addon = addon_path or _default_mitm_addon()
    job_handle = create_kill_on_close_job()

    mitm_proc: subprocess.Popen[bytes] | None = None
    ide_proc: subprocess.Popen[bytes] | None = None
    ui_server: ThreadingHTTPServer | None = None
    ui_thread: Thread | None = None
    byom_server: ThreadingHTTPServer | None = None
    byom_thread: Thread | None = None
    wake_thread: Thread | None = None
    wake_restarts = 0
    wake_warned_dead = False
    max_wake_restarts = 3
    ctrl_handler_ref = None

    def _request_stop(*_args: object) -> None:
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _request_stop)
            except Exception:
                pass

    if os.name == "nt":
        try:
            handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def _console_ctrl(ctrl_type: int) -> bool:
                if ctrl_type in (0, 1, 2, 5, 6):  # CTRL_C, CTRL_BREAK, CTRL_CLOSE, LOGOFF, SHUTDOWN
                    stop_event.set()
                    _terminate_proc(mitm_proc)
                    if kill_ide_on_exit:
                        _terminate_proc(ide_proc)
                    if ui_server is not None:
                        try:
                            ui_server.shutdown()
                        except Exception:
                            pass
                    close_job_handle(job_handle)
                    return True
                return False

            ctrl_handler_ref = handler_type(_console_ctrl)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(ctrl_handler_ref, True)
        except Exception:
            ctrl_handler_ref = None

    def _cleanup() -> None:
        stop_event.set()
        if wake_thread is not None and wake_thread.is_alive():
            try:
                wake_thread.join(timeout=2.0)
            except Exception:
                pass
        _terminate_proc(mitm_proc)
        if kill_ide_on_exit:
            _terminate_proc(ide_proc)
        if ui_server is not None:
            try:
                ui_server.shutdown()
                ui_server.server_close()
            except Exception:
                pass
        if byom_server is not None:
            try:
                byom_server.shutdown()
                byom_server.server_close()
            except Exception:
                pass
        close_job_handle(job_handle)

    atexit.register(_cleanup)
    print("=== AntigravityFrostByte Single-Window Supervisor ===", flush=True)

    try:
        # 1. Start MITM Proxy (hidden, bound to Job Object)
        if _is_port_open(host, mitm_port):
            print(f"[ok] MITM Proxy already listening on {host}:{mitm_port}", flush=True)
        else:
            mitmdump_exe = shutil.which("mitmdump")
            if not mitmdump_exe:
                print("[warn] mitmdump not found on PATH; skipping MITM proxy.", flush=True)
            elif not addon.is_file():
                print(f"[warn] MITM addon not found at {addon}; skipping MITM proxy.", flush=True)
            else:
                mitm_dir.mkdir(parents=True, exist_ok=True)
                cmd = [
                    mitmdump_exe,
                    "-s",
                    str(addon),
                    "--set",
                    f"confdir={mitm_dir}",
                    "--listen-port",
                    str(mitm_port),
                    "--set",
                    "termlog_verbosity=warn",
                    "--set",
                    "http2=true",
                    "--set",
                    "http3=false",
                    "--set",
                    "http2_ping_keepalive=10",
                    "--allow-hosts",
                    r"(.*\.)?(googleapis\.com|openai\.com|chatgpt\.com)",
                ]
                kwargs: dict[str, object] = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = _CREATE_NO_WINDOW
                mitm_proc = subprocess.Popen(cmd, **kwargs)  # type: ignore[arg-type]
                assign_process_to_job(job_handle, mitm_proc)
                for _ in range(25):
                    if _is_port_open(host, mitm_port, timeout=0.15) or mitm_proc.poll() is not None:
                        break
                    time.sleep(0.15)
                if mitm_proc.poll() is not None:
                    print(f"[err] MITM Proxy exited early with code {mitm_proc.returncode}", flush=True)
                else:
                    print(f"[ok] MITM Proxy started on http://{host}:{mitm_port} (no extra window)", flush=True)

        # 2. Start Web Monitor UI in-process
        if _is_port_open(host, ui_port):
            url = f"http://{host}:{ui_port}/"
            if _probe_frostbyte_ui(host, ui_port):
                print(
                    f"[warn] FrostByte Web Monitor UI already listening at {url} "
                    "(reusing existing process; stop it before restart if updated UI/API code must load)",
                    flush=True,
                )
            else:
                print(
                    f"[warn] Port {ui_port} is occupied by a non-FrostByte service; skipping Web Monitor UI without terminating it.",
                    flush=True,
                )
        else:
            ui_server = ThreadingHTTPServer(
                (host, ui_port),
                make_handler(config, mitm_dir=mitm_dir, mitm_port=mitm_port),
            )
            ui_thread = Thread(target=ui_server.serve_forever, daemon=True)
            ui_thread.start()
            url = f"http://{host}:{ui_server.server_port}/"
            print(f"[ok] Web Monitor UI running at {url}", flush=True)

        # 2a. Start BYOM Provider Gateway in-process (loopback-only)
        byom_listening = False
        eff_byom_port = byom_port
        try:
            from .byom.config import load_byom_config
            from .byom.gateway import create_byom_server

            byom_cfg = load_byom_config(mitm_dir)
            eff_byom_port = byom_cfg.port or byom_port
            if byom_cfg.enabled:
                if _is_port_open(host, eff_byom_port):
                    byom_listening = True
                    print(f"[ok] BYOM Gateway already listening on http://{host}:{eff_byom_port}", flush=True)
                else:
                    byom_server = create_byom_server(host=host, port=eff_byom_port, mitm_dir=mitm_dir)
                    byom_thread = Thread(target=byom_server.serve_forever, name="frostbyte-byom-gw", daemon=True)
                    byom_thread.start()
                    byom_listening = True
                    print(f"[ok] BYOM Gateway running at http://{host}:{byom_server.server_port}", flush=True)
        except Exception as exc:
            print(f"[warn] BYOM Gateway failed to start: {exc}", flush=True)

        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass

        # 2b. CIE wake-from-idle supervisor (bounded, idle-gated; disable with FROSTBYTE_CIE_WAKE=0)
        def _start_wake_thread() -> Thread | None:
            try:
                from . import cie_wake as _cw

                if _cw.wake_enabled():
                    th = Thread(
                        target=_cw.wake_watch_loop,
                        args=(stop_event, None),
                        name="frostbyte-cie-wake",
                        daemon=True,
                    )
                    th.start()
                    return th
            except Exception as exc:
                print(f"[warn] CIE wake supervisor failed to start: {exc}", flush=True)
            return None

        wake_thread = _start_wake_thread()
        if wake_thread is not None:
            print("[ok] CIE wake supervisor running (idle-gated headless build worker).", flush=True)
        # 3. Optionally launch Antigravity IDE (detached unless kill_ide_on_exit is set)
        if launch_ide:
            ide_exe = _default_ide_path()
            if ide_exe.is_file():
                if _is_process_running(ide_exe.name):
                    print(f"[ok] {ide_exe.name} is already running.", flush=True)
                else:
                    env = os.environ.copy()
                    mitm_listening = _is_port_open(host, mitm_port)
                    if mitm_listening:
                        apply_mitm_proxy_env(
                            env,
                            host=host,
                            mitm_port=mitm_port,
                            mitm_dir=mitm_dir,
                            byom_port=(byom_server.server_port if byom_server is not None else (eff_byom_port if byom_listening else None)),
                        )
                    ide_kwargs: dict[str, object] = {
                        "env": env,
                        "stdin": subprocess.DEVNULL,
                        "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL,
                    }
                    if not kill_ide_on_exit:
                        if os.name == "nt":
                            ide_kwargs["creationflags"] = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
                        else:
                            ide_kwargs["start_new_session"] = True
                    ide_proc = subprocess.Popen([str(ide_exe)], **ide_kwargs)  # type: ignore[arg-type]
                    if kill_ide_on_exit:
                        assign_process_to_job(job_handle, ide_proc)
                    if mitm_listening:
                        print(f"[ok] Launched {ide_exe.name} with proxy env.", flush=True)
                    else:
                        print(f"[ok] Launched {ide_exe.name} without proxy env (MITM inactive).", flush=True)
            else:
                print(f"[info] Antigravity IDE not found at {ide_exe}", flush=True)

        targets = "MITM, UI & IDE" if kill_ide_on_exit else "MITM & UI"
        while not stop_event.is_set():
            if mitm_proc is not None and mitm_proc.poll() is not None:
                print(f"[warn] MITM Proxy stopped (code {mitm_proc.returncode}).", flush=True)
                mitm_proc = None
            if wake_thread is not None and not wake_thread.is_alive():
                if wake_restarts < max_wake_restarts:
                    wake_restarts += 1
                    print(
                        f"[warn] CIE wake supervisor stopped unexpectedly; restarting ({wake_restarts}/{max_wake_restarts}).",
                        flush=True,
                    )
                    wake_thread = _start_wake_thread()
                elif not wake_warned_dead:
                    wake_warned_dead = True
                    print(
                        "[warn] CIE wake supervisor stopped and reached restart cap; running degraded.",
                        flush=True,
                    )
            stop_event.wait(0.5)
    finally:
        _cleanup()
        if os.name == "nt" and ctrl_handler_ref is not None:
            try:
                ctypes.windll.kernel32.SetConsoleCtrlHandler(ctrl_handler_ref, False)
            except Exception:
                pass

    return 0
