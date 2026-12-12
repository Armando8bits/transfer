"""
Pruebas de transfer.py (main.py). Solo biblioteca estandar.

Ejecutar desde la carpeta del proyecto:
    python -m unittest -v test_transfer
"""

import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

import main

MB = 1024 * 1024


class TransferTestCase(unittest.TestCase):
    """Levanta un receptor real en localhost con un puerto libre."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.recv_dir = self.tmp / "recv"
        self.src_dir = self.tmp / "src"
        self.recv_dir.mkdir()
        self.src_dir.mkdir()
        self.code = "123456"
        self.srv = main.Receiver(("127.0.0.1", 0), self.recv_dir.resolve(), self.code)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_file(self, name, size):
        data = os.urandom(size)
        path = self.src_dir / name
        path.write_bytes(data)
        return path, data

    def send(self, path, name=None, code=None, sha256=None):
        """Envio con reintentos, como lo haria el emisor real ante cortes."""
        last = None
        for _ in range(50):
            try:
                return main.send_one("127.0.0.1", self.port, code or self.code,
                                     path, name or path.name, path.stat().st_size,
                                     sha256=sha256)
            except ConnectionError as e:  # p. ej. receptor aun ocupado
                last = e
                time.sleep(0.1)
        raise last

    def recv(self, name):
        return (self.recv_dir / name).read_bytes()


class TestEnvio(TransferTestCase):

    def test_envio_completo_llega_identico(self):
        path, data = self.make_file("a.bin", 3 * MB)
        self.assertTrue(self.send(path))
        self.assertEqual(self.recv("a.bin"), data)
        self.assertFalse((self.recv_dir / "a.bin.part").exists())

    def test_archivo_ya_completo_se_omite(self):
        path, data = self.make_file("d.bin", 2 * MB)
        self.send(path)
        mtime = (self.recv_dir / "d.bin").stat().st_mtime_ns
        self.assertTrue(self.send(path))  # segundo envio: no debe reescribir
        self.assertEqual(self.recv("d.bin"), data)
        self.assertEqual((self.recv_dir / "d.bin").stat().st_mtime_ns, mtime)


class TestReanudacion(TransferTestCase):

    def test_reanuda_tras_corte_de_conexion(self):
        path, data = self.make_file("b.bin", 3 * MB)
        half = len(data) // 2

        # Simula un corte: envia la mitad del archivo y cierra la conexion.
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        rfile = sock.makefile("rb")
        main.send_json(sock, {"code": self.code, "name": "b.bin", "size": len(data)})
        self.assertEqual(main.read_json(rfile)["status"], "ok")
        sock.sendall(data[:half])
        rfile.close()  # sin esto el socket no se cierra de verdad
        sock.shutdown(socket.SHUT_RDWR)
        sock.close()

        self.assertTrue(self.send(path))
        self.assertEqual(self.recv("b.bin"), data)
        self.assertFalse((self.recv_dir / "b.bin.part").exists())

    def test_completa_parcial_dejado_por_scp(self):
        path, data = self.make_file("c.bin", 3 * MB)
        # Archivo incompleto con el nombre final, como lo deja scp/sftp.
        (self.recv_dir / "c.bin").write_bytes(data[: 1 * MB])

        self.assertTrue(self.send(path))
        self.assertEqual(self.recv("c.bin"), data)
        self.assertFalse((self.recv_dir / "c.bin.part").exists())


class TestSeguridad(TransferTestCase):

    def test_codigo_incorrecto_se_rechaza(self):
        path, _ = self.make_file("x.bin", 1 * MB)
        with self.assertRaises(PermissionError):
            main.send_one("127.0.0.1", self.port, "000000",
                          path, path.name, path.stat().st_size)
        self.assertFalse((self.recv_dir / "x.bin").exists())
        self.assertFalse((self.recv_dir / "x.bin.part").exists())

    def test_rutas_fuera_del_destino_se_bloquean(self):
        for name in ["../x", "/etc/passwd", "a/../../x", ""]:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self.srv.safe_dest(name)

    def test_ruta_normal_queda_dentro_del_destino(self):
        dest = self.srv.safe_dest("sub/ok.bin")
        self.assertIn(self.recv_dir.resolve(), dest.parents)


class TestVerificacion(TransferTestCase):

    def test_sha_correcto_se_acepta(self):
        path, data = self.make_file("e.bin", 2 * MB)
        sha = main.file_sha256(path)
        self.assertTrue(main.send_one("127.0.0.1", self.port, self.code,
                                      path, path.name, len(data), sha256=sha))
        self.assertEqual(self.recv("e.bin"), data)

    def test_sha_incorrecto_descarta_el_archivo(self):
        path, _ = self.make_file("f.bin", 2 * MB)
        with self.assertRaises(ConnectionError):
            main.send_one("127.0.0.1", self.port, self.code,
                          path, path.name, path.stat().st_size, sha256="0" * 64)
        self.assertFalse((self.recv_dir / "f.bin").exists())
        self.assertTrue((self.recv_dir / "f.bin.corrupto").exists())

    def test_mismo_nombre_y_tamano_distinto_no_se_sobrescribe(self):
        path, data = self.make_file("g.bin", 2 * MB)
        (self.recv_dir / "g.bin").write_bytes(os.urandom(2 * MB))
        before = self.recv("g.bin")
        with self.assertRaises(PermissionError):
            main.send_one("127.0.0.1", self.port, self.code, path, path.name,
                          len(data), sha256=main.file_sha256(path))
        self.assertEqual(self.recv("g.bin"), before)

    def test_reanuda_con_sha256_y_completa_bien(self):
        path, data = self.make_file("h.bin", 3 * MB)
        half = len(data) // 2
        sha = main.file_sha256(path)
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        rfile = sock.makefile("rb")
        main.send_json(sock, {"code": self.code, "name": "h.bin",
                              "size": len(data), "sha256": sha})
        self.assertEqual(main.read_json(rfile)["status"], "ok")
        sock.sendall(data[:half])
        rfile.close()
        sock.shutdown(socket.SHUT_RDWR)
        sock.close()
        self.assertTrue(self.send(path, sha256=sha))
        self.assertEqual(self.recv("h.bin"), data)

    def test_zip_valido_y_danado(self):
        import zipfile
        zpath = self.src_dir / "ok.zip"
        with zipfile.ZipFile(zpath, "w") as z:
            z.writestr("a.txt", "hola " * 1000)
        ok, _ = main.check_archive(zpath)
        self.assertTrue(ok)
        bad = self.src_dir / "malo.zip"
        bad.write_bytes(os.urandom(4096))
        ok, _ = main.check_archive(bad)
        self.assertFalse(ok)

    def test_rar_con_cabecera_incorrecta(self):
        p = self.src_dir / "x.rar"
        p.write_bytes(b"no es rar" * 10)
        ok, _ = main.check_archive(p)
        self.assertFalse(ok)

    def test_otro_tipo_no_se_valida(self):
        p = self.src_dir / "t.txt"
        p.write_text("x")
        self.assertIsNone(main.check_archive(p))


if __name__ == "__main__":
    unittest.main()
