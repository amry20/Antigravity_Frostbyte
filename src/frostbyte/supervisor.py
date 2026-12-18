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
    confdir: Path | None = None,
    addon_path: Path | None = None,
    open_browser: bool = True,
    launch_ide: bool = False,
    kill_ide_on_exit: bool = False,
    auto_cdp_login: bool = False,
    cdp_refresh_minutes: float = 5.0,
) -> int:
    """Run MITM proxy + Web UI in a single foreground console window."""
    stop_event = Event()
    mitm_dir = confdir or _default_mitm_confdir()
    addon = addon_path or _default_mitm_addon()
    job_handle = create_kill_on_close_job()

    mitm_proc: subprocess.Popen[bytes] | None = None
    ide_proc: subprocess.Popen[bytes] | None = None
    ui_server: ThreadingHTTPServer | None = None
    ui_thread: Thread | None = None
    ctrl_handler_ref = None
    sidecar_thread: Thread | None = None
    sidecar_state: dict = {}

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
        try:
            from . import web_relay_cdp

            if web_relay_cdp.get_browser_login_status().get("active"):
                web_relay_cdp.cancel_browser_login()
        except Exception:
            pass
        _terminate_proc(mitm_proc)
        if kill_ide_on_exit:
            _terminate_proc(ide_proc)
        if sidecar_thread is not None:
            try:
                stop_event.set()
                sidecar_thread.join(timeout=6.0)
            except Exception:
                pass
            try:
                from . import sidecar_manager

                sidecar_manager.stop_process(sidecar_state.get("proc"))
            except Exception:
                pass
        if ui_server is not None:
            try:
                ui_server.shutdown()
                ui_server.server_close()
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
        try:
            from . import web_relay_store

            relay_dir_reap = None if (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip() else (config.data_dir / "web_relay")
            reaped_tasks = web_relay_store.reap_orphaned_running_tasks(
                max_age_seconds=0.0,
                base_dir=relay_dir_reap,
            )
            if reaped_tasks > 0:
                print(f"[ok] Reaped {reaped_tasks} orphaned Web Relay task(s).", flush=True)
        except Exception:
            pass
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

        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass

        if auto_cdp_login or cdp_refresh_minutes > 0:
            try:
                from . import web_relay_cdp

                relay_dir = None if (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip() else (config.data_dir / "web_relay")
                web_relay_cdp.start_web_relay_keepalive_thread(
                    stop_event=stop_event,
                    base_dir=relay_dir,
                    auto_cdp_login=bool(auto_cdp_login),
                    interval_minutes=float(cdp_refresh_minutes),
                    on_log=lambda msg: print(msg, flush=True),
                )
                print(
                    f"[ok] Web Relay keepalive active (interval={float(cdp_refresh_minutes):.1f}m, auto_cdp_login={bool(auto_cdp_login)})",
                    flush=True,
                )
            except Exception as exc:
                print(f"[warn] Web Relay keepalive failed to start: {exc}", flush=True)

        # 2b. Sidecar relay transport (gemini-web2api exe) when enabled.
        try:
            from . import sidecar_manager, web_relay_store

            if sidecar_manager.enabled():
                relay_dir_sc = (
                    None
                    if (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip()
                    else (config.data_dir / "web_relay")
                )
                try:
                    cookie_file = str(relay_dir_sc / "cookie.txt") if relay_dir_sc else str(web_relay_store.resolve_web_relay_dir() / "cookie.txt")
                except Exception:
                    cookie_file = ""
                sc_port = sidecar_manager.sidecar_port()
                sidecar_thread, sidecar_state = sidecar_manager.start_sidecar_supervisor(
                    stop_event=stop_event,
                    cookie_file=cookie_file,
                    port=sc_port,
                    on_log=lambda m: print(m, flush=True),
                    on_spawn=(lambda p: assign_process_to_job(job_handle, p)) if job_handle else None,
                )
                for _ in range(24):
                    if sidecar_state.get("api_key") or stop_event.is_set():
                        break
                    stop_event.wait(0.5)
                if sidecar_state.get("api_key"):
                    try:
                        web_relay_store.update_state(
                            {
                                "sidecar_url": f"http://127.0.0.1:{sc_port}",
                                "sidecar_api_key": str(sidecar_state.get("api_key") or ""),
                                "sidecar_port": sc_port,
                                "sidecar_default_model": sidecar_manager.DEFAULT_MODEL,
                            },
                            base_dir=relay_dir_sc,
                        )
                    except Exception:
                        pass
                    print(f"[ok] Web Relay sidecar transport active on http://127.0.0.1:{sc_port}", flush=True)
                else:
                    print("[warn] sidecar did not report a key; sidecar transport may not connect.", flush=True)
        except Exception as exc:
            print(f"[warn] Web Relay sidecar supervisor failed to start: {exc}", flush=True)

        # 2b. CIE wake-from-idle supervisor (bounded, idle-gated; disable with FROSTBYTE_CIE_WAKE=0)
        try:
            from . import cie_wake as _cw

            if _cw.wake_enabled():
                _wake_th = Thread(target=_cw.wake_watch_loop, args=(stop_event, None), name="frostbyte-cie-wake", daemon=True)
                _wake_th.start()
                print("[ok] CIE wake supervisor running (idle-gated headless build worker).", flush=True)
        except Exception as exc:
            print(f"[warn] CIE wake supervisor failed to start: {exc}", flush=True)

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
                        apply_mitm_proxy_env(env, host=host, mitm_port=mitm_port, mitm_dir=mitm_dir)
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
        print(f"Running in single window. Close this window (X) or press Ctrl+C to stop {targets}.", flush=True)
        while not stop_event.is_set():
            if mitm_proc is not None and mitm_proc.poll() is not None:
                print(f"[warn] MITM Proxy stopped (code {mitm_proc.returncode}).", flush=True)
                mitm_proc = None
            stop_event.wait(0.5)
    finally:
        _cleanup()
        if os.name == "nt" and ctrl_handler_ref is not None:
            try:
                ctypes.windll.kernel32.SetConsoleCtrlHandler(ctrl_handler_ref, False)
            except Exception:
                pass

    return 0
