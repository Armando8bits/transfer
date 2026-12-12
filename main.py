#!/usr/bin/env python3
"""
transfer.py - Transferencia de archivos grandes por red local con reanudacion
automatica. Solo usa la biblioteca estandar de Python (3.8+).

Receptor (Linux):
    python3 transfer.py receive --dir ~/Descargas

Emisor (Windows):
    python transfer.py send 192.168.1.25 --code 123456 "C:\\ruta\\archivo.zip" "C:\\ruta\\carpeta"

Si la conexion se corta, el emisor espera unos segundos, se reconecta y
continua desde el ultimo byte recibido. Tambien reanuda archivos parciales
que hayan quedado de scp/sftp con el mismo nombre.
"""

import argparse
import hashlib
import hmac
import json
import os
import secrets
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath

DEFAULT_PORT = 5001
CHUNK = 1024 * 1024  # 1 MiB
SOCK_TIMEOUT = 60  # segundos sin datos antes de dar la conexion por muerta
RETRY_WAIT = 5  # segundos entre reintentos
VERIFY_TIMEOUT = 3600  # segundos que el emisor espera la verificacion del receptor
PART_SUFFIX = ".part"


# ---------------------------------------------------------------- utilidades

def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def fmt_eta(seconds):
    if seconds is None or seconds < 0 or seconds > 99 * 3600:
        return "--:--"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_dur(seconds):
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} h {m} min"
    if m:
        return f"{m} min {s} s"
    return f"{s} s"


def enable_keepalive(sock):
    """Activa TCP keepalive para detectar conexiones muertas mas rapido."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if hasattr(socket, "TCP_KEEPIDLE"):  # Linux
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 4)
    elif hasattr(socket, "SIO_KEEPALIVE_VALS"):  # Windows
        sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 15000, 5000))


def send_json(sock, obj):
    sock.sendall((json.dumps(obj) + "\n").encode("utf-8"))


def read_json(rfile):
    line = rfile.readline(64 * 1024)
    if not line:
        raise ConnectionError("conexion cerrada por el otro equipo")
    return json.loads(line.decode("utf-8"))


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no envia paquetes
        return s.getsockname()[0]
    except OSError:
        return "IP-DE-ESTE-EQUIPO"
    finally:
        s.close()


def print_summary(rows, title):
    """rows: dicts con name, size, sent, secs y note."""
    if not rows:
        return
    print(f"\n{title}")
    print(f"  {'archivo':<38} {'tamano':>10} {'transf.':>10} {'tiempo':>14} {'media':>12}  nota")
    total_sent = 0
    total_secs = 0.0
    for r in rows:
        rate = r["sent"] / r["secs"] if r["secs"] > 0 else 0
        name = r["name"] if len(r["name"]) <= 38 else "..." + r["name"][-35:]
        print(f"  {name:<38} {human(r['size']):>10} {human(r['sent']):>10} "
              f"{fmt_dur(r['secs']):>14} {human(rate) + '/s':>12}  {r['note']}")
        total_sent += r["sent"]
        total_secs += r["secs"]
    rate = total_sent / total_secs if total_secs > 0 else 0
    print(f"  Total: {human(total_sent)} en {fmt_dur(total_secs)}, "
          f"media {human(rate)}/s")


# ------------------------------------------------- bloqueo de suspension

# ---------------------------------------------- verificacion de integridad

def file_sha256(path, label=None):
    """SHA-256 de un archivo. Si se da label, muestra el progreso."""
    size = os.path.getsize(path)
    prog = Progress(label, size) if label else None
    h = hashlib.sha256()
    done = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            h.update(chunk)
            done += len(chunk)
            if prog:
                prog.update(done)
    if prog:
        prog.update(size, final=True)
    return h.hexdigest()


def check_archive(path):
    """Valida ZIP y RAR sin paquetes nuevos.

    Devuelve (ok, detalle), o None si el tipo no es ZIP ni RAR."""
    ext = path.suffix.lower()
    if ext == ".zip":
        try:
            with zipfile.ZipFile(path) as z:
                dano = z.testzip()
                n = len(z.infolist())
        except Exception as e:
            return False, f"ZIP no valido: {e}"
        if dano:
            return False, f"ZIP con entrada danada: {dano}"
        return True, f"ZIP valido ({n} entradas, CRC correcto)"
    if ext == ".rar":
        with open(path, "rb") as f:
            cabecera = f.read(7)
        if not cabecera.startswith(b"Rar!\x1a\x07"):
            return False, "RAR no valido: cabecera incorrecta"
        herramienta = None
        if shutil.which("unrar"):
            herramienta = ["unrar", "t", "-idq", str(path)]
        elif shutil.which("7z"):
            herramienta = ["7z", "t", str(path)]
        if herramienta is None:
            return True, "RAR: cabecera correcta (instala unrar o 7z para verificar el contenido)"
        r = subprocess.run(herramienta, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if r.returncode == 0:
            return True, f"RAR valido (verificado con {herramienta[0]})"
        return False, f"RAR danado (verificado con {herramienta[0]})"
    return None


class Spinner:
    """Indicador de actividad (|, /, -, barra invertida) para esperas sin barra de progreso. Solo ASCII."""

    FRAMES = "|/-\\"

    def __init__(self, texto):
        self.texto = texto
        self._fin = threading.Event()
        self._hilo = None

    def _girar(self):
        i = 0
        while not self._fin.is_set():
            sys.stdout.write(f"\r{self.FRAMES[i % len(self.FRAMES)]} {self.texto}")
            sys.stdout.flush()
            i += 1
            self._fin.wait(0.15)

    def __enter__(self):
        self._hilo = threading.Thread(target=self._girar, daemon=True)
        self._hilo.start()
        return self

    def __exit__(self, *exc):
        self._fin.set()
        self._hilo.join()
        sys.stdout.write("\r" + " " * (len(self.texto) + 4) + "\r")
        sys.stdout.flush()
        return False


_BLOQUEOS_ACTIVOS = []
_BLOQUEOS_LOCK = threading.Lock()


class SleepGuard:
    """Impide la suspension (y en Windows, el apagado de pantalla) mientras
    dura una transferencia. Llama a stop() al terminar."""

    def __init__(self):
        self.kind = None
        self.proc = None
        self.active = False

    def start(self):
        self._registrar(True)
        if sys.platform == "win32":
            try:
                import ctypes
                ES_CONTINUOUS = 0x80000000
                ES_SYSTEM_REQUIRED = 0x00000001
                ES_DISPLAY_REQUIRED = 0x00000002
                previo = ctypes.windll.kernel32.SetThreadExecutionState(
                    ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
                self.active = previo != 0  # 0 indica fallo
                self.kind = "win" if self.active else None
            except Exception:
                self.active = False
        elif shutil.which("systemd-inhibit"):
            try:
                self.proc = subprocess.Popen(
                    ["systemd-inhibit", "--what=sleep:idle", "--mode=block",
                     "--who=transfer", "--why=Transferencia de archivos en curso",
                     "sleep", "infinity"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True)
                time.sleep(0.3)
                self.active = self.proc.poll() is None
            except OSError:
                self.active = False
        return self.active

    def _registrar(self, activo):
        with _BLOQUEOS_LOCK:
            if activo and self not in _BLOQUEOS_ACTIVOS:
                _BLOQUEOS_ACTIVOS.append(self)
            elif not activo and self in _BLOQUEOS_ACTIVOS:
                _BLOQUEOS_ACTIVOS.remove(self)

    def stop(self):
        self._registrar(False)
        if self.kind == "win":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)  # ES_CONTINUOUS
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                pass
        self.kind = None
        self.proc = None
        self.active = False


def liberar_bloqueos():
    """Libera todos los bloqueos abiertos (usado al detener el programa)."""
    with _BLOQUEOS_LOCK:
        pendientes = list(_BLOQUEOS_ACTIVOS)
    for g in pendientes:
        g.stop()


def _señal_de_parada(signum, frame):
    # Convierte SIGTERM/SIGHUP (p. ej. cerrar la terminal) en una salida ordenada.
    raise KeyboardInterrupt


def registrar_senales():
    for nombre in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, nombre):
            signal.signal(getattr(signal, nombre), _señal_de_parada)


def check_sleep_guard():
    """Al inicio: prueba si se puede bloquear la suspension. Si no, avisa y pregunta."""
    probe = SleepGuard()
    ok = probe.start()
    probe.stop()
    if ok:
        print("[i] La suspension se bloqueara durante cada transferencia.\n")
        return
    print("\n[!] No se pudo bloquear la suspension ni el apagado de pantalla.")
    print("    Es RESPONSABILIDAD DEL USUARIO desactivarlos mientras dure la")
    print("    transferencia. Si el equipo se suspende, la copia se corta.")
    if not sys.stdin.isatty():
        print("[i] Sin terminal interactiva: se continua con esta advertencia.\n")
        return
    while True:
        r = input("    Ya lo configuraste? [S/N]: ").strip().upper()
        if r == "S":
            print("[i] Confirmado: suspension desactivada por el usuario.\n")
            return
        if r == "N":
            print("[!] Continuando. Debes estar atento a evitar suspensiones en AMBOS equipos "
                  "durante la transferencia.\n")
            return
        print("    Responde S o N.")


# ------------------------------------------------------------------ receptor

class Receiver(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, root, code):
        super().__init__(addr, ReceiveHandler)
        self.root = root
        self.code = code
        self.locks = {}
        self.locks_guard = threading.Lock()
        self.results = []  # estadisticas de los archivos recibidos completos

    def lock_for(self, path):
        with self.locks_guard:
            return self.locks.setdefault(str(path), threading.Lock())

    def safe_dest(self, name):
        rel = PurePosixPath(name)
        if rel.is_absolute() or not rel.parts or any(p in ("..", "") for p in rel.parts):
            raise ValueError(f"nombre de archivo no valido: {name!r}")
        dest = self.root.joinpath(*rel.parts).resolve()
        if self.root not in dest.parents:
            raise ValueError(f"ruta fuera de la carpeta destino: {name!r}")
        return dest


def hash_parcial(h, path, n, label):
    """Alimenta el hash h con los primeros n bytes de path, mostrando progreso."""
    prog = Progress(label, n)
    hecho = 0
    with open(path, "rb") as f:
        while hecho < n:
            chunk = f.read(min(CHUNK, n - hecho))
            if not chunk:
                break
            h.update(chunk)
            hecho += len(chunk)
            prog.update(hecho)
    prog.update(n, final=True)


class ReceiveHandler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            self._atender()
        except OSError as e:
            # El emisor pudo cerrar la conexion en cualquier momento (p. ej. Ctrl+C).
            print(f"\n[x] {self.client_address[0]}: conexion cerrada ({e})")

    def _atender(self):
        srv = self.server
        sock = self.request
        sock.settimeout(SOCK_TIMEOUT)
        enable_keepalive(sock)
        peer = self.client_address[0]

        try:
            hdr = read_json(self.rfile)
        except Exception:
            return

        if not hmac.compare_digest(str(hdr.get("code", "")), srv.code):
            send_json(sock, {"status": "error", "msg": "codigo incorrecto"})
            print(f"\n[!] {peer}: codigo incorrecto, conexion rechazada")
            return

        try:
            name = str(hdr["name"])
            size = int(hdr["size"])
            dest = srv.safe_dest(name)
        except Exception as e:
            send_json(sock, {"status": "error", "msg": str(e)})
            return

        lock = srv.lock_for(dest)
        if not lock.acquire(blocking=False):
            send_json(sock, {"status": "busy"})
            return

        guard = SleepGuard()
        guard.start()
        try:
            self.receive_file(sock, name, size, dest, hdr.get("sha256"))
        finally:
            guard.stop()
            lock.release()

    def receive_file(self, sock, name, size, dest, sha256=None):
        part = dest.with_name(dest.name + PART_SUFFIX)
        dest.parent.mkdir(parents=True, exist_ok=True)

        # Archivo completo con el nombre final: se compara, no se vuelve a enviar.
        # Archivo incompleto con el nombre final (p. ej. de scp/sftp): pasa a .part.
        if dest.exists() and not part.exists():
            have = dest.stat().st_size
            if have == size:
                if sha256 and file_sha256(dest) != sha256:
                    send_json(sock, {"status": "error",
                                     "msg": f"ya existe un {name} distinto con el mismo tamano"})
                    print(f"\n[X] {name}: ya existe uno distinto con el mismo tamano (no se sobrescribe)")
                    return
                send_json(sock, {"status": "done"})
                print(f"[=] {name}: ya estaba completo, se omite")
                return
            if have < size:
                dest.rename(part)
            else:
                send_json(sock, {"status": "error",
                                 "msg": f"{name} ya existe en destino y es mas grande"})
                return

        offset = part.stat().st_size if part.exists() else 0
        if offset > size:
            send_json(sock, {"status": "error",
                             "msg": f"el parcial de {name} es mas grande que el original"})
            return

        # El hash cubre todo el archivo: lo ya recibido antes + lo que llega ahora.
        h = hashlib.sha256() if sha256 else None
        if h and offset:
            hash_parcial(h, part, offset, f"SHA-256 de lo ya recibido {name}")

        send_json(sock, {"status": "ok", "offset": offset})
        if offset:
            print(f"[>] {name}: reanudando desde {human(offset)} de {human(size)}")
        else:
            print(f"[>] {name}: recibiendo {human(size)}")

        t0 = time.monotonic()
        prog = Progress(name, size)
        remaining = size - offset
        prog.update(offset)
        with open(part, "ab") as f:
            try:
                while remaining > 0:
                    data = sock.recv(min(CHUNK, remaining))
                    if not data:
                        raise ConnectionError("el emisor cerro la conexion")
                    f.write(data)
                    if h:
                        h.update(data)
                    remaining -= len(data)
                    prog.update(size - remaining)
            except Exception as e:
                f.flush()
                got = size - remaining
                print(f"\n[x] {name}: conexion interrumpida en {human(got)} "
                      f"({got * 100 // max(size, 1)}%): {e}")
                return
            f.flush()
            os.fsync(f.fileno())
        prog.update(size, final=True)

        if h and h.hexdigest() != sha256:
            corrupto = dest.with_name(dest.name + ".corrupto")
            os.replace(part, corrupto)
            send_json(sock, {"status": "error",
                             "msg": "SHA-256 no coincide; el archivo se guardo como .corrupto"})
            print(f"[X] {name}: SHA-256 NO coincide. Guardado como {corrupto.name}")
            return
        if h:
            print(f"[h] {name}: SHA-256 correcto")

        part.rename(dest)
        send_json(sock, {"status": "complete"})
        elapsed = time.monotonic() - t0
        sent = size - offset
        rate = sent / elapsed if elapsed > 0 else 0
        self.server.results.append({
            "name": name, "size": size, "sent": sent, "secs": elapsed,
            "note": ", ".join(n for n in ["reanudado" if offset else "",
                                          "verificado SHA-256" if sha256 else ""] if n),
        })
        print(f"[OK] {name}: completo ({human(size)}) en {fmt_dur(elapsed)}, "
              f"media {human(rate)}/s")

        # La validacion del ZIP/RAR va despues de confirmar al emisor.
        with Spinner(f"{name}: validando estructura"):
            arch = check_archive(dest)
        if arch is not None:
            ok, detalle = arch
            print(f"{'[OK]' if ok else '[!]'} {name}: {detalle}")


def cmd_receive(args):
    root = Path(args.dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    code = args.code or f"{secrets.randbelow(10**6):06d}"

    check_sleep_guard()
    srv = Receiver(("0.0.0.0", args.port), root, code)
    ip = local_ip()
    print("=" * 60)
    print(f" Receptor listo. Guardando en: {root}")
    print(f" IP: {ip}   Puerto: {args.port}   Codigo: {code}")
    print()
    print(" En el otro equipo ejecuta:")
    print(f'   python transfer.py send {ip} --code {code} "RUTA\\ARCHIVO_O_CARPETA"')
    print()
    print(" Ctrl+C para detener.")
    print("=" * 60)
    registrar_senales()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nReceptor detenido.")
    finally:
        liberar_bloqueos()
        srv.server_close()
        print_summary(srv.results, "Resumen de la sesion de recepcion:")


# -------------------------------------------------------------------- emisor

def collect_files(paths):
    """Devuelve [(ruta_local, nombre_relativo_posix, tamano)]."""
    out = []
    for p in paths:
        p = Path(p).expanduser()
        if p.is_file():
            out.append((p, p.name, p.stat().st_size))
        elif p.is_dir():
            base = p.parent
            for f in sorted(p.rglob("*")):
                if f.is_file():
                    out.append((f, f.relative_to(base).as_posix(), f.stat().st_size))
        else:
            print(f"[!] No existe: {p}")
    return out


class Progress:
    def __init__(self, name, size):
        self.name = name
        self.size = size
        self.last_print = 0
        self.window = []  # (tiempo, bytes) para velocidad de los ultimos ~10 s
        self.frame = 0  # fotograma del indicador de actividad (| / - \)

    def update(self, done, final=False):
        now = time.monotonic()
        if not final and now - self.last_print < 0.5:
            return
        self.last_print = now
        self.window.append((now, done))
        while len(self.window) > 2 and now - self.window[0][0] > 10:
            self.window.pop(0)
        t0, b0 = self.window[0]
        speed = (done - b0) / (now - t0) if now > t0 else 0
        eta = (self.size - done) / speed if speed > 0 else None
        pct = done * 100 / self.size if self.size else 100
        short = self.name if len(self.name) <= 40 else "..." + self.name[-37:]
        frame = Spinner.FRAMES[self.frame % len(Spinner.FRAMES)]
        self.frame += 1
        line = (f"\r{frame} {short:<40} {pct:5.1f}%  {human(done):>10} / {human(self.size):<10}"
                f" {human(speed):>10}/s  ETA {fmt_eta(eta)}")
        sys.stdout.write(line)
        sys.stdout.flush()
        if final:
            sys.stdout.write("\n")


def send_one(host, port, code, path, name, size, counter=None, sha256=None):
    """Intenta enviar un archivo una vez. Devuelve True si termino.

    counter (dict opcional) acumula "bytes" enviados y marca "skipped"."""
    with socket.create_connection((host, port), timeout=15) as sock:
        sock.settimeout(VERIFY_TIMEOUT)  # el receptor puede tardar en preparar la recepcion
        enable_keepalive(sock)
        rfile = sock.makefile("rb")
        send_json(sock, {"code": code, "name": name, "size": size, "sha256": sha256})
        with Spinner(f"{name}: esperando al receptor"):
            resp = read_json(rfile)
        status = resp.get("status")

        if status == "done":
            print(f"[=] {name}: ya estaba completo en el receptor")
            if counter is not None:
                counter["skipped"] = True
            return True
        if status == "busy":
            raise ConnectionError("el receptor aun esta cerrando la conexion anterior")
        if status == "error":
            raise PermissionError(resp.get("msg", "error del receptor"))
        if status != "ok":
            raise ConnectionError(f"respuesta inesperada: {resp}")

        offset = int(resp["offset"])
        if offset:
            print(f"[>] {name}: reanudando desde {human(offset)}")
        sock.settimeout(SOCK_TIMEOUT)  # durante el envio: detectar conexiones muertas
        prog = Progress(name, size)
        done = offset
        prog.update(done)
        with open(path, "rb") as f:
            f.seek(offset)
            while done < size:
                chunk = f.read(min(CHUNK, size - done))
                if not chunk:
                    raise IOError("el archivo local se acorto durante el envio")
                sock.sendall(chunk)
                done += len(chunk)
                if counter is not None:
                    counter["bytes"] += len(chunk)
                prog.update(done)
        prog.update(done, final=True)

        sock.settimeout(VERIFY_TIMEOUT)  # el receptor confirma tras verificar
        with Spinner(f"{name}: esperando confirmacion del receptor"):
            resp = read_json(rfile)
        if resp.get("status") != "complete":
            raise ConnectionError(f"el receptor no confirmo: {resp}")
        print(f"[OK] {name}: completo")
        return True


def send_files(args, files, rows, failed):
    """Envia cada archivo con reintentos. Devuelve 0, o 130 si se cancela."""
    for path, name, size in files:
        try:
            sha = file_sha256(path, label=f"SHA-256 {name}")
        except KeyboardInterrupt:
            print("\nCancelado. Vuelve a ejecutar el mismo comando para continuar.")
            return 130
        except OSError as e:
            print(f"\n[!] {name}: no se pudo leer ({e})")
            failed.append(name)
            rows.append({"name": name, "size": size, "sent": 0, "secs": 0,
                         "note": f"FALLIDO: {e}"})
            continue
        attempt = 0
        counter = {"bytes": 0, "skipped": False}
        t0 = time.monotonic()
        while True:
            attempt += 1
            try:
                send_one(args.host, args.port, args.code, path, name, size, counter, sha256=sha)
                if counter["skipped"]:
                    note = "omitido (ya estaba)"
                else:
                    notas = ["verificado SHA-256"]
                    if attempt > 1:
                        notas.append(f"reconexiones: {attempt - 1}")
                    note = ", ".join(notas)
                rows.append({"name": name, "size": size, "sent": counter["bytes"],
                             "secs": time.monotonic() - t0, "note": note})
                break
            except PermissionError as e:
                print(f"\n[!] {name}: {e}")
                failed.append(name)
                rows.append({"name": name, "size": size, "sent": counter["bytes"],
                             "secs": time.monotonic() - t0, "note": f"FALLIDO: {e}"})
                break
            except KeyboardInterrupt:
                print("\nCancelado. Vuelve a ejecutar el mismo comando para continuar.")
                return 130
            except Exception as e:
                if args.max_retries and attempt >= args.max_retries:
                    print(f"\n[!] {name}: se agotaron los reintentos ({e})")
                    failed.append(name)
                    rows.append({"name": name, "size": size, "sent": counter["bytes"],
                                 "secs": time.monotonic() - t0,
                                 "note": "FALLIDO: reintentos agotados"})
                    break
                print(f"\n[~] Conexion perdida ({e}). Reintento {attempt} en {RETRY_WAIT} s...")
                try:
                    with Spinner(f"esperando {RETRY_WAIT} s antes de reintentar"):
                        time.sleep(RETRY_WAIT)
                except KeyboardInterrupt:
                    print("\nCancelado. Vuelve a ejecutar el mismo comando para continuar.")
                    return 130
    return 0


def cmd_send(args):
    registrar_senales()
    files = collect_files(args.paths)
    if not files:
        print("No hay archivos para enviar.")
        return 1
    total = sum(s for _, _, s in files)
    print(f"{len(files)} archivo(s), {human(total)} en total -> {args.host}:{args.port}\n")

    check_sleep_guard()
    rows = []
    failed = []
    guard = SleepGuard()
    guard.start()
    try:
        code = send_files(args, files, rows, failed)
    finally:
        liberar_bloqueos()

    print_summary(rows, "Resumen del envio:")
    if code:
        return code
    if failed:
        print("\nNo se pudieron enviar:")
        for n in failed:
            print("  -", n)
        return 1
    print("\nTodo enviado correctamente.")
    return 0


# ---------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Transferencia de archivos con reanudacion automatica.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("receive", help="esperar archivos (equipo que recibe)")
    r.add_argument("--dir", default="~/Descargas", help="carpeta destino (por defecto ~/Descargas)")
    r.add_argument("--port", type=int, default=DEFAULT_PORT)
    r.add_argument("--code", help="codigo de acceso (por defecto se genera uno)")

    s = sub.add_parser("send", help="enviar archivos o carpetas (equipo que envia)")
    s.add_argument("host", help="IP del receptor")
    s.add_argument("paths", nargs="+", help="archivos o carpetas a enviar")
    s.add_argument("--code", required=True, help="codigo que muestra el receptor")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.add_argument("--max-retries", type=int, default=0, help="0 = reintentar sin limite")

    args = ap.parse_args()
    if args.cmd == "receive":
        cmd_receive(args)
        return 0
    return cmd_send(args)


if __name__ == "__main__":
    sys.exit(main())
