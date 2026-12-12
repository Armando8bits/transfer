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
import hmac
import json
import os
import secrets
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path, PurePosixPath

DEFAULT_PORT = 5001
CHUNK = 1024 * 1024  # 1 MiB
SOCK_TIMEOUT = 60  # segundos sin datos antes de dar la conexion por muerta
RETRY_WAIT = 5  # segundos entre reintentos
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


class ReceiveHandler(socketserver.StreamRequestHandler):
    def handle(self):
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
            print(f"[!] {peer}: codigo incorrecto, conexion rechazada")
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

        try:
            self.receive_file(sock, name, size, dest)
        finally:
            lock.release()

    def receive_file(self, sock, name, size, dest):
        part = dest.with_name(dest.name + PART_SUFFIX)
        dest.parent.mkdir(parents=True, exist_ok=True)

        # Archivo completo con el nombre final: ya esta.
        # Archivo incompleto con el nombre final (p. ej. de scp/sftp): pasa a .part.
        if dest.exists() and not part.exists():
            have = dest.stat().st_size
            if have == size:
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

        send_json(sock, {"status": "ok", "offset": offset})
        if offset:
            print(f"[>] {name}: reanudando desde {human(offset)} de {human(size)}")
        else:
            print(f"[>] {name}: recibiendo {human(size)}")

        remaining = size - offset
        with open(part, "ab") as f:
            try:
                while remaining > 0:
                    data = sock.recv(min(CHUNK, remaining))
                    if not data:
                        raise ConnectionError("el emisor cerro la conexion")
                    f.write(data)
                    remaining -= len(data)
            except Exception as e:
                f.flush()
                got = size - remaining
                print(f"[x] {name}: conexion interrumpida en {human(got)} "
                      f"({got * 100 // max(size, 1)}%): {e}")
                return
            f.flush()
            os.fsync(f.fileno())

        part.rename(dest)
        send_json(sock, {"status": "complete"})
        print(f"[OK] {name}: completo ({human(size)})")


def cmd_receive(args):
    root = Path(args.dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    code = args.code or f"{secrets.randbelow(10**6):06d}"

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
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nReceptor detenido.")
    finally:
        srv.server_close()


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
        line = (f"\r{short:<40} {pct:5.1f}%  {human(done):>10} / {human(self.size):<10}"
                f" {human(speed):>10}/s  ETA {fmt_eta(eta)}")
        sys.stdout.write(line)
        sys.stdout.flush()
        if final:
            sys.stdout.write("\n")


def send_one(host, port, code, path, name, size):
    """Intenta enviar un archivo una vez. Devuelve True si termino."""
    with socket.create_connection((host, port), timeout=15) as sock:
        sock.settimeout(SOCK_TIMEOUT)
        enable_keepalive(sock)
        rfile = sock.makefile("rb")
        send_json(sock, {"code": code, "name": name, "size": size})
        resp = read_json(rfile)
        status = resp.get("status")

        if status == "done":
            print(f"[=] {name}: ya estaba completo en el receptor")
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
                prog.update(done)
        prog.update(done, final=True)

        resp = read_json(rfile)
        if resp.get("status") != "complete":
            raise ConnectionError(f"el receptor no confirmo: {resp}")
        print(f"[OK] {name}: completo")
        return True


def cmd_send(args):
    files = collect_files(args.paths)
    if not files:
        print("No hay archivos para enviar.")
        return 1
    total = sum(s for _, _, s in files)
    print(f"{len(files)} archivo(s), {human(total)} en total -> {args.host}:{args.port}\n")

    failed = []
    for path, name, size in files:
        attempt = 0
        while True:
            attempt += 1
            try:
                send_one(args.host, args.port, args.code, path, name, size)
                break
            except PermissionError as e:
                print(f"\n[!] {name}: {e}")
                failed.append(name)
                break
            except KeyboardInterrupt:
                print("\nCancelado. Vuelve a ejecutar el mismo comando para continuar.")
                return 130
            except Exception as e:
                if args.max_retries and attempt >= args.max_retries:
                    print(f"\n[!] {name}: se agotaron los reintentos ({e})")
                    failed.append(name)
                    break
                print(f"\n[~] Conexion perdida ({e}). Reintento {attempt} en {RETRY_WAIT} s...")
                try:
                    time.sleep(RETRY_WAIT)
                except KeyboardInterrupt:
                    print("\nCancelado. Vuelve a ejecutar el mismo comando para continuar.")
                    return 130

    print()
    if failed:
        print("No se pudieron enviar:")
        for n in failed:
            print("  -", n)
        return 1
    print("Todo enviado correctamente.")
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