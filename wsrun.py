#!/usr/bin/env python3
"""
wsrun - Ejecuta en esta PC los comandos que llegan por jsonwss desde wsrungui.

Se conecta como cliente a jsonwss (por defecto ws://127.0.0.1:8765/wsrun),
espera órdenes de la app wsrungui de Runik, las ejecuta con bash en esta PC y
manda la salida de vuelta a la misma sala, donde la lee wsrungui.

Solo usa la biblioteca estándar de Python (3.10 o superior). No hace falta pip.

Uso:
    python3 wsrun.py                         # ws://127.0.0.1:8765/wsrun
    python3 wsrun.py --servidor ws://192.168.1.12:8765 --sala wsrun
    python3 wsrun.py --mostrar-clave         # muestra la clave para cargar en wsrungui
    python3 wsrun.py --clave-nueva miclave   # cambia la clave

Seguridad: jsonwss reenvía todo a todos los de la sala, así que la clave NUNCA
viaja. wsrungui firma cada orden con md5(clave|nonce|id|comando); wsrun
comprueba la firma y no acepta dos veces el mismo id (no se puede repetir una
orden copiada). El nonce cambia cada vez que wsrun arranca.

Mensajes (wsrungui -> wsrun, llevan la clave "wsrungui"):
    {"wsrungui": "hola"}                                    pide el estado
    {"wsrungui": "ejecutar", "id": "a1", "cmd": "ls -la", "firma": "..."}
    {"wsrungui": "cancelar", "id": "a1", "firma": "..."}    firma de "cancelar"
    {"wsrungui": "descargar", "id": "d1", "url": "https://youtu.be/...", "firma": md5(clave|nonce|d1|descargar|url)}
    {"wsrungui": "lista"}                                   pide la lista de audios descargados
    {"wsrungui": "borrar", "nombre": "tema.mp3", "firma": md5(clave|nonce|borrar|nombre)}

Mensajes (wsrun -> wsrungui, llevan la clave "wsrun"):
    {"wsrun": "estado", "host", "usuario", "cwd", "nonce", "version", "corriendo": [ids], "http": 8766}
    {"wsrun": "descarga", "id", "url", "estado": "inicio"|"progreso"|"listo"|"error",
                          "porcentaje", "archivo", "detalle"}
    {"wsrun": "lista", "archivos": [{"nombre", "bytes", "fecha"}]}   (los más nuevos primero)

Descargas: "descargar" baja la url como mp3 con yt-dlp en la carpeta de
descargas, y un servidor HTTP la sirve en http://IP-de-la-PC:8766/<nombre>
para que wsrungui la reproduzca.
    {"wsrun": "inicio", "id", "cmd", "cwd"}
    {"wsrun": "salida", "id", "texto"}                     la salida va llegando por partes
    {"wsrun": "fin", "id", "codigo", "cwd", "segundos", "truncado"}
    {"wsrun": "error", "id", "detalle"}

Proyectos de audio-mix: por el mismo servidor HTTP, en /mix/ (ver README.md).
Videos de ipcam: igual, en /cam/.
Audios que se mandan los jugadores de Juegos: en /juegos/, sin clave y con límites.
Los pedidos que llegan por un túnel (ngrok) y no son de /mix/, /cam/ ni /juegos/ se pasan a jsonwss.
"""

import argparse
import asyncio
import base64
import codecs
import collections
import getpass
import hashlib
import html
import json
import logging
import mimetypes
import os
import re
import shutil
import secrets
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, unquote, urlparse

VERSION = "1.9"
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MENSAJE = 1024 * 1024           # lo mismo que acepta jsonwss
TROZO = 16 * 1024                   # máximo de texto por mensaje "salida"
ENVIAR_CADA = 0.15                  # segundos: junta la salida antes de mandarla
SIN_NOTICIAS = 100                  # jsonwss hace ping cada 30 s: si no llega nada, reconecta

DIR = os.path.dirname(os.path.abspath(__file__))
ARCHIVO_CLAVE = os.path.join(DIR, "wsrun.clave")
SCRIPT = os.path.join(DIR, "wsrun.sh")

log = logging.getLogger("wsrun")


# ---------------------------------------------------------------- clave
def leer_clave():
    try:
        with open(ARCHIVO_CLAVE, encoding="utf-8") as f:
            c = f.read().strip()
        if c:
            return c
    except FileNotFoundError:
        pass
    # Primera vez: se crea una clave fácil de tipear (sin letras que se confundan).
    letras = "abcdefghjkmnpqrstuvwxyz23456789"
    c = "".join(secrets.choice(letras) for _ in range(8))
    guardar_clave(c)
    log.info("Se creó una clave nueva: %s  (cargala en wsrungui)", c)
    return c


def guardar_clave(c):
    with open(ARCHIVO_CLAVE, "w", encoding="utf-8") as f:
        f.write(c.strip() + "\n")
    try:
        os.chmod(ARCHIVO_CLAVE, 0o600)
    except OSError:
        pass


def md5(texto):
    return hashlib.md5(texto.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- WebSocket (cliente)
class Cerrado(Exception):
    pass


class Conexion:
    """Cliente WebSocket mínimo (RFC 6455) con asyncio, sin dependencias."""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.lock = asyncio.Lock()
        self.cerrada = False

    @classmethod
    async def abrir(cls, url, timeout=10):
        u = urlparse(url)
        if u.scheme != "ws":
            raise ValueError("solo se admite ws:// (jsonwss en la red local)")
        host = u.hostname or "127.0.0.1"
        puerto = u.port or 80
        ruta = u.path or "/"
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, puerto), timeout)
        clave = base64.b64encode(os.urandom(16)).decode()
        pedido = (f"GET {ruta} HTTP/1.1\r\n"
                  f"Host: {host}:{puerto}\r\n"
                  "Upgrade: websocket\r\n"
                  "Connection: Upgrade\r\n"
                  f"Sec-WebSocket-Key: {clave}\r\n"
                  "Sec-WebSocket-Version: 13\r\n\r\n")
        writer.write(pedido.encode())
        await writer.drain()
        resp = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        lineas = resp.decode("latin-1").split("\r\n")
        if " 101 " not in lineas[0] + " ":
            writer.close()
            raise Cerrado("el servidor no aceptó WebSocket: " + lineas[0])
        esperado = base64.b64encode(hashlib.sha1((clave + GUID).encode()).digest()).decode()
        cab = {}
        for l in lineas[1:]:
            if ":" in l:
                k, v = l.split(":", 1)
                cab[k.strip().lower()] = v.strip()
        if cab.get("sec-websocket-accept") != esperado:
            writer.close()
            raise Cerrado("respuesta de handshake inválida")
        return cls(reader, writer)

    async def _enviar_frame(self, opcode, datos=b""):
        if self.cerrada:
            raise Cerrado("conexión cerrada")
        cab = bytearray([0x80 | opcode])
        n = len(datos)
        if n < 126:
            cab.append(0x80 | n)
        elif n < 65536:
            cab.append(0x80 | 126)
            cab += struct.pack("!H", n)
        else:
            cab.append(0x80 | 127)
            cab += struct.pack("!Q", n)
        mascara = os.urandom(4)
        cuerpo = bytearray(datos)
        for i in range(n):
            cuerpo[i] ^= mascara[i & 3]
        async with self.lock:
            try:
                self.writer.write(bytes(cab) + mascara + bytes(cuerpo))
                await self.writer.drain()
            except (ConnectionError, OSError) as e:
                self.cerrada = True
                raise Cerrado(str(e))

    async def enviar_json(self, obj):
        texto = json.dumps(obj, ensure_ascii=False)
        await self._enviar_frame(0x1, texto.encode("utf-8"))

    async def _leer_frame(self):
        b1, b2 = await self.reader.readexactly(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        n = b2 & 0x7F
        if n == 126:
            (n,) = struct.unpack("!H", await self.reader.readexactly(2))
        elif n == 127:
            (n,) = struct.unpack("!Q", await self.reader.readexactly(8))
        if n > MAX_MENSAJE * 2:
            raise Cerrado("mensaje demasiado grande")
        mascara = await self.reader.readexactly(4) if b2 & 0x80 else None
        datos = bytearray(await self.reader.readexactly(n))
        if mascara:
            for i in range(n):
                datos[i] ^= mascara[i & 3]
        return fin, opcode, bytes(datos)

    async def recibir(self):
        """Próximo mensaje de texto (str). Contesta pings solo."""
        partes, tipo = [], None
        while True:
            fin, opcode, datos = await self._leer_frame()
            if opcode == 0x8:
                self.cerrada = True
                raise Cerrado("el servidor cerró la conexión")
            if opcode == 0x9:
                await self._enviar_frame(0xA, datos)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                tipo, partes = opcode, [datos]
            elif opcode == 0x0 and tipo is not None:
                partes.append(datos)
            else:
                raise Cerrado("frame inesperado")
            if fin:
                if tipo != 0x1:
                    partes, tipo = [], None
                    continue
                return b"".join(partes).decode("utf-8", "replace")

    def cerrar(self):
        self.cerrada = True
        try:
            self.writer.close()
        except Exception:
            pass


# ---------------------------------------------------------------- Ejecutor
# El comando corre con bash en la carpeta actual; al terminar (aunque haga exit)
# bash anota su carpeta final, así "cd /tmp" queda para el comando siguiente.
SCRIPT_BASH = ('trap \'pwd > "$WSRUN_PWD"\' EXIT\n'
               'cd -- "$WSRUN_CWD" 2>/dev/null || cd ~\n'
               'eval "$WSRUN_CMD"\n')


class WsRun:
    def __init__(self, args):
        self.args = args
        self.clave = leer_clave()
        self.nonce = secrets.token_hex(8)
        self.cwd = os.path.expanduser("~")
        self.ids_usados = set()
        self.procesos = {}          # id -> proceso
        self.bajando = set()        # urls que se están descargando
        self.ws = None
        self.host = socket.gethostname()
        try:
            self.usuario = getpass.getuser()
        except Exception:
            self.usuario = "?"

    def url(self):
        s = self.args.servidor.rstrip("/")
        if not s.startswith("ws://"):
            s = "ws://" + s
        return s + "/" + self.args.sala

    async def mandar(self, obj):
        ws = self.ws
        if ws is None or ws.cerrada:
            return
        try:
            await ws.enviar_json(obj)
        except Cerrado:
            pass

    async def mandar_estado(self):
        await self.mandar({"wsrun": "estado", "host": self.host, "usuario": self.usuario,
                           "cwd": self.cwd, "nonce": self.nonce, "version": VERSION,
                           "corriendo": list(self.procesos.keys()), "http": self.args.http_puerto})

    # ---------- órdenes ----------
    async def atender(self, msg):
        try:
            o = json.loads(msg)
        except ValueError:
            return
        if not isinstance(o, dict):
            return
        if "jsonwss" in o:
            # Cuando entra alguien a la sala (por ejemplo wsrungui), se presenta.
            if o.get("jsonwss") == "clientes" and o.get("evento") == "entra":
                await self.mandar_estado()
            return
        orden = o.get("wsrungui")
        if orden is None:
            return                       # mensajes propios u otras apps: se ignoran
        if orden == "hola":
            await self.mandar_estado()
        elif orden == "ejecutar":
            await self.orden_ejecutar(o)
        elif orden == "cancelar":
            await self.orden_cancelar(o)
        elif orden == "descargar":
            await self.orden_descargar(o)
        elif orden == "lista":
            await self.mandar_lista()
        elif orden == "borrar":
            await self.orden_borrar(o)

    def firma_ok(self, *partes, firma):
        esperado = md5("|".join([self.clave, self.nonce, *partes]))
        return isinstance(firma, str) and secrets.compare_digest(esperado, firma.lower())

    async def orden_ejecutar(self, o):
        cid = str(o.get("id", ""))[:64]
        cmd = o.get("cmd", "")
        if not cid or not isinstance(cmd, str) or not cmd.strip():
            await self.mandar({"wsrun": "error", "id": cid, "detalle": "Orden incompleta"})
            return
        if not self.firma_ok(cid, cmd, firma=o.get("firma")):
            log.warning("Firma incorrecta para %r", cmd)
            await self.mandar({"wsrun": "error", "id": cid,
                               "detalle": "Firma incorrecta: revisá la clave en wsrungui",
                               "nonce": self.nonce})
            return
        if cid in self.ids_usados:
            await self.mandar({"wsrun": "error", "id": cid, "detalle": "Orden repetida, no se ejecuta"})
            return
        self.ids_usados.add(cid)
        if len(self.ids_usados) > 5000:
            self.ids_usados = set(list(self.ids_usados)[-2500:])  # (los viejos no sirven igual: cambia el nonce al reiniciar)
        asyncio.create_task(self.ejecutar(cid, cmd))

    async def orden_cancelar(self, o):
        cid = str(o.get("id", ""))
        if not self.firma_ok("cancelar", cid, firma=o.get("firma")):
            await self.mandar({"wsrun": "error", "id": cid, "detalle": "Firma incorrecta al cancelar"})
            return
        p = self.procesos.get(cid)
        if p and p.returncode is None:
            log.info("Cancelando %s", cid)
            for sen in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sen)
                except ProcessLookupError:
                    break
                try:
                    await asyncio.wait_for(p.wait(), 2)
                    break
                except asyncio.TimeoutError:
                    pass

    async def ejecutar(self, cid, cmd):
        log.info("Ejecutar [%s] en %s: %s", cid, self.cwd, cmd)
        await self.mandar({"wsrun": "inicio", "id": cid, "cmd": cmd, "cwd": self.cwd})
        t0 = time.monotonic()
        fd, archivo_pwd = tempfile.mkstemp(prefix="wsrun-pwd-")
        os.close(fd)
        # Los comandos usan las bibliotecas del sistema, no las del Python compilado.
        env = {k: v for k, v in os.environ.items() if k not in ("LD_LIBRARY_PATH", "LD_LIBRARY")}
        env.update({"WSRUN_CMD": cmd, "WSRUN_CWD": self.cwd, "WSRUN_PWD": archivo_pwd,
                    "TERM": "dumb", "COLUMNS": str(self.args.columnas), "LANG": env.get("LANG", "C.UTF-8")})
        truncado = False
        codigo = -1
        try:
            p = await asyncio.create_subprocess_exec(
                "bash", "-c", SCRIPT_BASH, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                start_new_session=True)
        except Exception as e:
            await self.mandar({"wsrun": "error", "id": cid, "detalle": f"No se pudo ejecutar: {e}"})
            os.unlink(archivo_pwd)
            return
        self.procesos[cid] = p
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        buf, total, ultimo_envio = "", 0, time.monotonic()

        async def vaciar():
            nonlocal buf
            while buf:
                parte, buf = buf[:TROZO], buf[TROZO:]
                await self.mandar({"wsrun": "salida", "id": cid, "texto": parte})

        try:
            while True:
                try:
                    datos = await asyncio.wait_for(p.stdout.read(4096), ENVIAR_CADA)
                except asyncio.TimeoutError:
                    await vaciar()
                    ultimo_envio = time.monotonic()
                    continue
                if not datos:
                    break
                if total < self.args.max_salida:
                    datos = datos[: self.args.max_salida - total]
                    buf += dec.decode(datos)
                    total += len(datos)
                    if total >= self.args.max_salida:
                        truncado = True
                elif not truncado:
                    truncado = True
                if len(buf) >= TROZO or time.monotonic() - ultimo_envio >= ENVIAR_CADA:
                    await vaciar()
                    ultimo_envio = time.monotonic()
            buf += dec.decode(b"", final=True)
            await vaciar()
            codigo = await p.wait()
        finally:
            self.procesos.pop(cid, None)
            try:
                with open(archivo_pwd, encoding="utf-8", errors="replace") as f:
                    nuevo = f.read().strip()
                if nuevo and os.path.isdir(nuevo):
                    self.cwd = nuevo
            except OSError:
                pass
            try:
                os.unlink(archivo_pwd)
            except OSError:
                pass
        seg = round(time.monotonic() - t0, 2)
        log.info("Fin [%s] código %s en %.2f s", cid, codigo, seg)
        await self.mandar({"wsrun": "fin", "id": cid, "codigo": codigo, "cwd": self.cwd,
                           "segundos": seg, "truncado": truncado})

    # ---------- descargas de audio (yt-dlp) ----------
    async def mandar_lista(self):
        await self.mandar({"wsrun": "lista", "archivos": listar_audios(self.args.descargas)})

    async def orden_borrar(self, o):
        nombre = o.get("nombre", "")
        if not isinstance(nombre, str) or not self.firma_ok("borrar", nombre, firma=o.get("firma")):
            await self.mandar({"wsrun": "error", "detalle": "Firma incorrecta al borrar"})
            return
        ruta = ruta_segura(self.args.descargas, nombre)
        if ruta and os.path.isfile(ruta):
            os.unlink(ruta)
            log.info("Borrado %s", nombre)
        await self.mandar_lista()

    async def orden_descargar(self, o):
        cid = str(o.get("id", ""))[:64]
        url = o.get("url", "")
        if not cid or not isinstance(url, str) or not re.match(r"^https?://\S+$", url.strip()):
            await self.mandar({"wsrun": "descarga", "id": cid, "url": url, "estado": "error",
                               "detalle": "No es una url válida"})
            return
        url = url.strip()
        if not self.firma_ok(cid, "descargar", url, firma=o.get("firma")):
            await self.mandar({"wsrun": "error", "id": cid,
                               "detalle": "Firma incorrecta: revisá la clave en wsrungui", "nonce": self.nonce})
            return
        if cid in self.ids_usados:
            return
        self.ids_usados.add(cid)
        if url in self.bajando:
            await self.mandar({"wsrun": "descarga", "id": cid, "url": url, "estado": "error",
                               "detalle": "Esa url ya se está descargando"})
            return
        asyncio.create_task(self.descargar(cid, url))

    def comando_ytdlp(self):
        c = shutil.which(self.args.ytdlp) or (self.args.ytdlp if os.path.isfile(self.args.ytdlp) else None)
        if c:
            return [c]
        try:                                   # yt-dlp instalado con pip en este mismo Python
            import yt_dlp  # noqa: F401
            return [sys.executable, "-m", "yt_dlp"]
        except Exception:
            return None

    async def descargar(self, cid, url):
        carpeta = self.args.descargas
        os.makedirs(carpeta, exist_ok=True)
        ytdlp = self.comando_ytdlp()
        if not ytdlp:
            await self.mandar({"wsrun": "descarga", "id": cid, "url": url, "estado": "error",
                               "detalle": "No se encontró yt-dlp en la PC"})
            return
        log.info("Descargar [%s] %s", cid, url)
        self.bajando.add(url)
        await self.mandar({"wsrun": "descarga", "id": cid, "url": url, "estado": "inicio"})
        antes = {n: os.path.getmtime(os.path.join(carpeta, n)) for n in os.listdir(carpeta)}
        t0 = time.time()
        # yt-dlp corre como el alias dlp: con las bibliotecas de OpenSSL nuevas.
        env = dict(os.environ)
        libs = [d for d in self.args.ytdlp_libs.split(":") if d and os.path.isdir(d)]
        actuales = [d for d in env.get("LD_LIBRARY_PATH", "").split(":") if d]
        env["LD_LIBRARY_PATH"] = ":".join(libs + [d for d in actuales if d not in libs])
        cmd = ytdlp + ["--no-playlist", "--newline", "--no-mtime", "-x", "--audio-format", "mp3",
                       "--audio-quality", "0", "-P", carpeta, "-o", "%(title).80s [%(id)s].%(ext)s", url]
        archivo, ultimo_error, ultimo_aviso, codigo = None, "", 0.0, -1
        try:
            p = await asyncio.create_subprocess_exec(
                *cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, env=env, start_new_session=True)
        except Exception as e:
            self.bajando.discard(url)
            await self.mandar({"wsrun": "descarga", "id": cid, "url": url, "estado": "error",
                               "detalle": f"No se pudo ejecutar yt-dlp: {e}"})
            return
        self.procesos[cid] = p
        try:
            while True:
                linea = await p.stdout.readline()
                if not linea:
                    break
                linea = linea.decode("utf-8", "replace").strip()
                if not linea:
                    continue
                log.debug("yt-dlp: %s", linea)
                m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", linea)
                if m and time.monotonic() - ultimo_aviso >= 1:
                    ultimo_aviso = time.monotonic()
                    await self.mandar({"wsrun": "descarga", "id": cid, "url": url, "estado": "progreso",
                                       "porcentaje": float(m.group(1))})
                for patron in (r"\[ExtractAudio\] Destination: (.+)$",
                               r"\[ExtractAudio\] Not converting audio (.+?); file is already",
                               r"\[download\] (.+\.mp3) has already been downloaded"):
                    m = re.search(patron, linea)
                    if m:
                        archivo = os.path.basename(m.group(1).strip())
                if linea.startswith("ERROR"):
                    ultimo_error = linea
            codigo = await p.wait()
        finally:
            self.procesos.pop(cid, None)
            self.bajando.discard(url)
        # Por si no se pudo leer el nombre: el mp3 nuevo o modificado de la carpeta.
        if not archivo or not os.path.isfile(os.path.join(carpeta, archivo)):
            nuevos = [n for n in os.listdir(carpeta) if n.lower().endswith(".mp3")
                      and os.path.getmtime(os.path.join(carpeta, n)) >= t0 - 1 and antes.get(n) != os.path.getmtime(os.path.join(carpeta, n))]
            nuevos.sort(key=lambda n: os.path.getmtime(os.path.join(carpeta, n)), reverse=True)
            archivo = nuevos[0] if nuevos else None
        if codigo == 0 and archivo:
            log.info("Descargado [%s] %s", cid, archivo)
            await self.mandar({"wsrun": "descarga", "id": cid, "url": url, "estado": "listo", "archivo": archivo})
        else:
            detalle = "cancelada" if codigo < 0 else (ultimo_error or f"yt-dlp terminó con código {codigo}")
            log.warning("Descarga fallida [%s]: %s", cid, detalle)
            await self.mandar({"wsrun": "descarga", "id": cid, "url": url, "estado": "error", "detalle": detalle})
        await self.mandar_lista()

    # ---------- conexión ----------
    async def correr(self):
        espera = 1
        while True:
            try:
                self.ws = await Conexion.abrir(self.url())
            except Exception as e:
                log.warning("No se pudo conectar a %s (%s). Reintento en %d s", self.url(), e, espera)
                await asyncio.sleep(espera)
                espera = min(espera * 2, 30)
                continue
            espera = 1
            log.info("Conectado a %s", self.url())
            await self.mandar_estado()
            try:
                while True:
                    msg = await asyncio.wait_for(self.ws.recibir(), SIN_NOTICIAS)
                    await self.atender(msg)
            except asyncio.TimeoutError:
                log.warning("jsonwss no da señales hace %d s, se reconecta", SIN_NOTICIAS)
            except (Cerrado, asyncio.IncompleteReadError, ConnectionError, OSError) as e:
                log.warning("Se cortó la conexión: %s", e or type(e).__name__)
            finally:
                self.ws.cerrar()
                self.ws = None
            await asyncio.sleep(1)


# ---------------------------------------------------------------- servidor HTTP de audios
EXT_AUDIO = (".mp3", ".m4a", ".opus", ".ogg", ".wav", ".flac", ".webm")


def listar_audios(carpeta, maximo=300, extensiones=EXT_AUDIO):
    try:
        nombres = os.listdir(carpeta)
    except OSError:
        return []
    L = []
    for n in nombres:
        ruta = os.path.join(carpeta, n)
        if n.lower().endswith(extensiones) and not n.startswith(".") and os.path.isfile(ruta):
            st = os.stat(ruta)
            L.append({"nombre": n, "bytes": st.st_size, "fecha": int(st.st_mtime)})
    L.sort(key=lambda a: a["fecha"], reverse=True)
    return L[:maximo]


def ruta_segura(carpeta, nombre):
    """Ruta del archivo dentro de la carpeta, o None si intenta salirse."""
    if not nombre or "/" in nombre or "\\" in nombre or nombre.startswith("."):
        return None
    return os.path.join(carpeta, nombre)


EXT_AUDIOMIX = (".mp3", ".wav", ".ogg")   # los únicos formatos de audio-mix
EXT_CAMARAS = (".mp4",)               # los de ipcam
MAX_ARCHIVO = 500 * 1024 * 1024       # por archivo de un proyecto de audio-mix

# Audios de Juegos. No llevan firma: la clave de wsrun maneja la PC y Juegos es público. Por eso los límites.
JUEGOS_SEGUNDOS = 30
JUEGOS_MAX_AUDIO = 3 * 1024 * 1024    # 30 segundos en WAV son 2,6 MB; en mp3, 0,7 MB
JUEGOS_MAX_MINUTO = 20                # audios por minuto, entre todos
JUEGOS_AUDIO = re.compile(r"\d{8}-\d{6}_[a-z]{1,20}_[0-9a-f]{12}\.(mp3|wav)")


class ErrorHttp(Exception):
    def __init__(self, codigo, detalle, **extra):
        super().__init__(detalle)
        self.codigo, self.cuerpo = codigo, {"error": detalle, **extra}


class ServidorHttp:
    """Sirve los audios de la carpeta de descargas (GET/HEAD con Range, para poder adelantar)
    y guarda los proyectos de audio-mix (/mix/...) y los videos de ipcam (/cam/...).
    También los audios que se mandan los jugadores de Juegos (/juegos/...)."""

    def __init__(self, carpeta, wsrun=None, audios=None, proyectos=None, tunel_puerto=0, camaras=None,
                 juegos=None, juegos_max=0):
        self.carpeta = carpeta              # mp3 bajados por wsrungui
        self.audios = audios                # los de audio-mix
        self.pistas = os.path.join(audios, "pistas") if audios else None   # las que se eligen con las flechas
        if self.pistas:
            try:
                os.makedirs(self.pistas, exist_ok=True)
            except OSError as e:
                log.warning("No se pudo crear %s: %s", self.pistas, e)
        self.wsrun = wsrun                  # para comprobar las firmas
        self.proyectos = proyectos
        self.camaras = camaras              # videos de ipcam
        self.juegos = juegos                # audios de los jugadores de Juegos
        self.juegos_max = juegos_max        # bytes, toda la carpeta
        self.juegos_horas = collections.deque(maxlen=JUEGOS_MAX_MINUTO)
        self.tunel_puerto = tunel_puerto
        self.ids = collections.deque(maxlen=5000)   # ids de pedidos ya usados

    # ---------- túnel ----------
    async def pasar(self, datos, reader, writer):
        """Pasa la conexión tal cual a jsonwss (juegos por internet con ngrok)."""
        try:
            r2, w2 = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.tunel_puerto), 5)
        except (OSError, asyncio.TimeoutError):
            await self.responder(writer, 502, "Bad Gateway", {"Content-Length": 0})
            return

        async def copiar(de, a):
            try:
                while True:
                    d = await de.read(65536)
                    if not d:
                        break
                    a.write(d)
                    await a.drain()
                a.write_eof()
            except (ConnectionError, OSError):
                pass

        ida = None
        try:
            w2.write(datos)
            await w2.drain()
            ida = asyncio.create_task(copiar(reader, w2))
            await copiar(r2, writer)         # termina cuando jsonwss cierra
        finally:
            if ida:
                ida.cancel()
            w2.close()

    # ---------- audio-mix ----------
    async def responder_json(self, writer, obj, codigo=200):
        cuerpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        await self.responder(writer, codigo, "OK" if codigo < 400 else "Error",
                             {"Content-Type": "application/json; charset=utf-8",
                              "Content-Length": len(cuerpo), "Cache-Control": "no-store"}, cuerpo)

    def comprobar_firma(self, cab, metodo, ruta):
        """X-Id + X-Firma = md5(clave|nonce|id|mix|METODO|ruta). Cada id sirve una sola vez."""
        cid = cab.get("x-id", "")
        if not 8 <= len(cid) <= 64 or not self.wsrun.firma_ok(cid, "mix", metodo, ruta, firma=cab.get("x-firma")):
            raise ErrorHttp(403, "Firma incorrecta: revisá la clave de wsrun", nonce=self.wsrun.nonce)
        if cid in self.ids:
            raise ErrorHttp(403, "Pedido repetido")
        self.ids.append(cid)

    def listar_proyectos(self):
        L = []
        try:
            nombres = os.listdir(self.proyectos)
        except OSError:
            return L
        for n in nombres:
            ruta = os.path.join(self.proyectos, n, "proyecto.json")
            if os.path.isfile(ruta):
                L.append({"nombre": n, "fecha": int(os.path.getmtime(ruta))})
        L.sort(key=lambda p: p["fecha"], reverse=True)
        return L

    async def recibir_archivo(self, reader, writer, cab, destino):
        try:
            largo = int(cab.get("content-length", ""))
        except ValueError:
            raise ErrorHttp(411, "Falta el tamaño del archivo")
        if not 0 <= largo <= MAX_ARCHIVO:
            raise ErrorHttp(413, "El archivo es demasiado grande")
        carpeta = os.path.dirname(destino)
        os.makedirs(carpeta, exist_ok=True)
        if shutil.disk_usage(carpeta).free < largo + 100 * 1024 * 1024:
            raise ErrorHttp(507, "No hay espacio en el disco de la PC")
        if cab.get("expect", "").lower() == "100-continue":
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            await writer.drain()
        # Primero con otro nombre: si se corta la subida, queda el archivo anterior
        fd, temporal = tempfile.mkstemp(prefix=".subiendo-", dir=carpeta)
        try:
            with os.fdopen(fd, "wb") as f:
                falta = largo
                while falta > 0:
                    d = await asyncio.wait_for(reader.read(min(falta, 65536)), 60)
                    if not d:
                        raise ConnectionError("subida cortada")
                    f.write(d)
                    falta -= len(d)
            os.chmod(temporal, 0o644)
            os.replace(temporal, destino)
        except BaseException:
            try:
                os.unlink(temporal)
            except OSError:
                pass
            raise
        return largo

    async def recibir_audio(self, reader, writer, cab, nombre, carpeta):
        """Suma un mp3, wav u ogg a la carpeta, sin reemplazar otro."""
        if not ruta_segura(carpeta, nombre) or len(nombre.encode("utf-8")) > 230:
            raise ErrorHttp(400, "Nombre de archivo no válido")
        if not nombre.lower().endswith(EXT_AUDIOMIX):
            raise ErrorHttp(400, "Solo se pueden subir archivos mp3, wav u ogg")
        base, ext = os.path.splitext(nombre)
        i = 2
        while os.path.exists(os.path.join(carpeta, nombre)):
            nombre, i = f"{base} {i}{ext}", i + 1
        await self.recibir_archivo(reader, writer, cab, os.path.join(carpeta, nombre))
        log.info("audio-mix: audio subido %s", nombre)
        await self.responder_json(writer, {"nombre": nombre})

    async def descartar(self, reader, cab):
        """Lee lo que falte de una subida rechazada: si se corta antes, la app no llega a ver el error."""
        falta = int(cab["content-length"]) if cab.get("content-length", "").isdigit() else 0
        falta = min(falta, 50 * 1024 * 1024)
        while falta > 0:
            d = await asyncio.wait_for(reader.read(min(falta, 65536)), 10)
            if not d:
                break
            falta -= len(d)

    async def atender_mix(self, metodo, ruta, cab, reader, writer):
        partes = ruta.strip("/").split("/")[1:]
        if partes == ["estado"]:            # lo único sin firma: hace falta el nonce para firmar
            await self.responder_json(writer, {"wsrun": VERSION, "host": self.wsrun.host, "nonce": self.wsrun.nonce})
            return
        self.comprobar_firma(cab, metodo, ruta)
        if metodo == "GET" and partes == ["audios"]:
            await self.responder_json(writer, listar_audios(self.audios, extensiones=EXT_AUDIOMIX))
        elif metodo == "GET" and len(partes) == 2 and partes[0] == "audio":
            await self.mandar_archivo(writer, metodo, ruta_segura(self.audios, partes[1]), cab)
        elif metodo == "GET" and partes == ["pistas"]:
            await self.responder_json(writer, listar_audios(self.pistas, extensiones=EXT_AUDIOMIX))
        elif metodo == "GET" and len(partes) == 2 and partes[0] == "pista":
            await self.mandar_archivo(writer, metodo, ruta_segura(self.pistas, partes[1]), cab)
        elif metodo == "PUT" and len(partes) == 2 and partes[0] == "audio":
            await self.recibir_audio(reader, writer, cab, partes[1], self.audios)
        elif metodo == "PUT" and len(partes) == 2 and partes[0] == "descarga":   # los que muestra wsrungui
            await self.recibir_audio(reader, writer, cab, partes[1], self.carpeta)
            await self.wsrun.mandar_lista()
        elif metodo == "GET" and partes == ["proyectos"]:
            await self.responder_json(writer, self.listar_proyectos())
        elif len(partes) in (2, 3) and partes[0] == "proyecto":
            carpeta = ruta_segura(self.proyectos, partes[1])
            if not carpeta or len(partes[1].encode("utf-8")) > 200:
                raise ErrorHttp(400, "Nombre de proyecto no válido")
            if metodo == "GET" and len(partes) == 2:
                L = []
                if os.path.isdir(carpeta):
                    L = [{"nombre": n, "bytes": os.path.getsize(os.path.join(carpeta, n))}
                         for n in sorted(os.listdir(carpeta)) if not n.startswith(".")]
                await self.responder_json(writer, L)
                return
            archivo = ruta_segura(carpeta, partes[2]) if len(partes) == 3 else None
            if not archivo or len(partes[2].encode("utf-8")) > 240 \
                    or not (partes[2] == "proyecto.json" or partes[2].lower().endswith(EXT_AUDIO)):
                raise ErrorHttp(400, "Nombre de archivo no válido")
            if metodo == "GET":
                await self.mandar_archivo(writer, metodo, archivo, cab)
            elif metodo == "PUT":
                n = await self.recibir_archivo(reader, writer, cab, archivo)
                log.info("audio-mix: guardado %s/%s (%d bytes)", partes[1], partes[2], n)
                await self.responder_json(writer, {"ok": True, "bytes": n})
            else:
                raise ErrorHttp(405, "Pedido no válido")
        else:
            raise ErrorHttp(404, "No existe")

    async def atender_cam(self, metodo, ruta, cab, reader, writer):
        """Videos grabados por ipcam. El celular borra el suyo recién cuando acá quedó completo."""
        partes = ruta.strip("/").split("/")[1:]
        self.comprobar_firma(cab, metodo, ruta)
        if metodo == "GET" and partes == ["videos"]:
            await self.responder_json(writer, listar_audios(self.camaras, 5000, EXT_CAMARAS))
            return
        if len(partes) != 2 or partes[0] != "video":
            raise ErrorHttp(404, "No existe")
        nombre = partes[1]
        archivo = ruta_segura(self.camaras, nombre)
        if not archivo or len(nombre.encode("utf-8")) > 230 or not nombre.lower().endswith(EXT_CAMARAS):
            raise ErrorHttp(400, "Nombre de archivo no válido")
        if metodo == "PUT":
            if cab.get("content-length") == "0":
                raise ErrorHttp(400, "El video está vacío")
            n = await self.recibir_archivo(reader, writer, cab, archivo)
            log.info("ipcam: guardado %s (%d bytes)", nombre, n)
            await self.responder_json(writer, {"nombre": nombre, "bytes": n})
        elif metodo == "GET":
            await self.mandar_archivo(writer, metodo, archivo, cab)
        elif metodo == "DELETE":
            if os.path.isfile(archivo):
                os.unlink(archivo)
                log.info("ipcam: borrado %s", nombre)
            await self.responder_json(writer, {"ok": True})
        else:
            raise ErrorHttp(405, "Pedido no válido")

    async def atender_juegos(self, metodo, ruta, cab, reader, writer):
        """Audios cortos entre los jugadores. El nombre lo elige wsrun y no se puede adivinar:
        solo lo sabe quien lo recibe por la mesa. No hay forma de pedir la lista ni de borrar."""
        partes = ruta.strip("/").split("/")[1:]
        if metodo == "GET" and partes == ["estado"]:
            await self.responder_json(writer, {"wsrun": VERSION, "audios": True, "segundos": JUEGOS_SEGUNDOS})
            return
        if len(partes) != 2 or partes[0] != "audio":
            raise ErrorHttp(404, "No existe")
        if metodo in ("GET", "HEAD"):
            valido = JUEGOS_AUDIO.fullmatch(partes[1])
            await self.mandar_archivo(writer, metodo, os.path.join(self.juegos, partes[1]) if valido else None, cab)
            return
        if metodo != "PUT":
            raise ErrorHttp(405, "Pedido no válido")
        m = re.fullmatch(r"([a-z]{1,20})\.(mp3|wav)", partes[1])
        if not m:
            raise ErrorHttp(400, "Nombre de archivo no válido")
        largo = cab.get("content-length", "")
        if not re.fullmatch(r"\d{1,12}", largo) or int(largo) < 100:
            raise ErrorHttp(400, "El audio está vacío")
        if int(largo) > JUEGOS_MAX_AUDIO:
            raise ErrorHttp(413, f"El audio es muy largo: el máximo son {JUEGOS_SEGUNDOS} segundos")
        ahora = time.monotonic()
        if len(self.juegos_horas) == JUEGOS_MAX_MINUTO and ahora - self.juegos_horas[0] < 60:
            raise ErrorHttp(429, "Se mandaron muchos audios juntos. Probá en un minuto")
        self.juegos_horas.append(ahora)
        try:
            ocupado = sum(a.stat().st_size for a in os.scandir(self.juegos) if a.is_file())
        except FileNotFoundError:
            ocupado = 0
        if ocupado + int(largo) > self.juegos_max:
            log.warning("Juegos: la carpeta %s está llena, no se aceptan más audios", self.juegos)
            raise ErrorHttp(507, "La carpeta de audios de la PC está llena")
        nombre = f"{time.strftime('%Y%m%d-%H%M%S')}_{m.group(1)}_{secrets.token_hex(6)}.{m.group(2)}"
        archivo = os.path.join(self.juegos, nombre)
        n = await self.recibir_archivo(reader, writer, cab, archivo)
        with open(archivo, "rb") as f:
            c = f.read(12)
        es = c[:4] == b"RIFF" and c[8:] == b"WAVE" if m.group(2) == "wav" \
            else c[:3] == b"ID3" or (c[0] == 0xFF and c[1] & 0xE0 == 0xE0)
        if not es:
            os.unlink(archivo)
            raise ErrorHttp(400, "El archivo no es un audio")
        log.info("Juegos: audio %s (%d bytes)", nombre, n)
        await self.responder_json(writer, {"nombre": nombre, "bytes": n})

    async def responder(self, writer, codigo, texto, cabeceras, cuerpo=b""):
        lineas = [f"HTTP/1.1 {codigo} {texto}"] + [f"{k}: {v}" for k, v in cabeceras.items()]
        lineas += ["Access-Control-Allow-Origin: *", "Connection: close", "", ""]
        writer.write("\r\n".join(lineas).encode("utf-8") + cuerpo)
        await writer.drain()

    async def mandar_archivo(self, writer, metodo, archivo, cab):
        if not archivo or not os.path.isfile(archivo):
            await self.responder(writer, 404, "Not Found", {"Content-Length": 0})
            return
        total = os.path.getsize(archivo)
        ini, fin, codigo, texto = 0, total - 1, 200, "OK"
        m = re.match(r"bytes=(\d*)-(\d*)$", cab.get("range", ""))
        if m and total > 0 and (m.group(1) or m.group(2)):
            if m.group(1):
                ini = int(m.group(1))
                fin = min(int(m.group(2)), total - 1) if m.group(2) else total - 1
            else:
                ini = max(0, total - int(m.group(2)))
            if ini > fin or ini >= total:
                await self.responder(writer, 416, "Range Not Satisfiable",
                                     {"Content-Range": f"bytes */{total}", "Content-Length": 0})
                return
            codigo, texto = 206, "Partial Content"
        largo = fin - ini + 1 if total else 0
        cabeceras = {"Content-Type": mimetypes.guess_type(archivo)[0] or "application/octet-stream",
                     "Content-Length": largo, "Accept-Ranges": "bytes"}
        if codigo == 206:
            cabeceras["Content-Range"] = f"bytes {ini}-{fin}/{total}"
        await self.responder(writer, codigo, texto, cabeceras)
        if metodo == "GET" and largo > 0:
            with open(archivo, "rb") as f:
                await asyncio.get_running_loop().sendfile(writer.transport, f, ini, largo)

    async def atender(self, reader, writer):
        try:
            datos = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
            lineas = datos.decode("latin-1").split("\r\n")
            partes = lineas[0].split(" ")
            metodo = partes[0]
            cab = {}
            for l in lineas[1:]:
                if ":" in l:
                    k, v = l.split(":", 1)
                    cab[k.strip().lower()] = v.strip()
            ruta = unquote(partes[1].split("?", 1)[0]) if len(partes) > 1 else ""
            if self.wsrun and ruta.startswith(("/mix/", "/cam/", "/juegos/")):
                try:
                    atender = {"mix": self.atender_mix, "cam": self.atender_cam,
                               "juegos": self.atender_juegos}[ruta.split("/")[1]]
                    await atender(metodo, ruta, cab, reader, writer)
                except ErrorHttp as e:
                    await self.responder_json(writer, e.cuerpo, e.codigo)
                    await self.descartar(reader, cab)
                return
            # Por internet solo se llega a /mix/ y /cam/, que piden firma, y a los audios de /juegos/.
            # Lo demás es de jsonwss.
            if "x-forwarded-for" in cab:
                if self.tunel_puerto > 0:
                    await self.pasar(datos, reader, writer)
                else:
                    await self.responder(writer, 404, "Not Found", {"Content-Length": 0})
                return
            if metodo not in ("GET", "HEAD"):
                await self.responder(writer, 405, "Method Not Allowed", {"Content-Length": 0})
                return
            if ruta in ("/", "/lista.json"):
                L = listar_audios(self.carpeta)
                if ruta == "/lista.json":
                    cuerpo, tipo = json.dumps(L, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"
                else:
                    filas = "".join(f'<li><a href="/{quote(a["nombre"])}">{html.escape(a["nombre"])}</a></li>' for a in L)
                    cuerpo = ("<!doctype html><meta charset=utf-8><title>wsrun</title>"
                              "<body style='background:#000;color:#fff;font:bold 22px sans-serif'>"
                              f"<h1>Audios de wsrun</h1><ul>{filas}</ul>").replace("<a ", "<a style='color:#fff' ").encode("utf-8")
                    tipo = "text/html; charset=utf-8"
                await self.responder(writer, 200, "OK", {"Content-Type": tipo, "Content-Length": len(cuerpo)},
                                     b"" if metodo == "HEAD" else cuerpo)
                return
            await self.mandar_archivo(writer, metodo, ruta_segura(self.carpeta, ruta.lstrip("/")), cab)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                ConnectionError, OSError):
            pass
        except Exception as e:
            log.debug("HTTP: %s", e)
        finally:
            try:
                writer.close()
            except Exception:
                pass


# ---------------------------------------------------------------- auto-actualización
async def git(*argumentos, timeout=60):
    env = {k: v for k, v in os.environ.items() if k not in ("LD_LIBRARY_PATH", "LD_LIBRARY")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = await asyncio.create_subprocess_exec(
        "git", *argumentos, cwd=DIR, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        salida, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, "tiempo agotado"
    return proc.returncode, salida.decode("utf-8", "replace").strip()


async def vigilar_repo(cada):
    """Si hay un commit nuevo en GitHub, lanza 'wsrun.sh actualizar' (detiene, git pull, reinicia)."""
    try:
        cod, rama = await git("rev-parse", "--abbrev-ref", "HEAD")
    except FileNotFoundError:
        log.warning("Auto-actualización desactivada: git no está instalado")
        return
    if cod != 0 or not os.path.exists(SCRIPT):
        log.warning("Auto-actualización desactivada (no es un repositorio git o falta wsrun.sh)")
        return
    log.info("Auto-actualización activa: se revisa GitHub (rama %s) cada %d s", rama, cada)
    while True:
        await asyncio.sleep(cada)
        cod, local = await git("rev-parse", "HEAD")
        cod2, remoto = await git("ls-remote", "origin", f"refs/heads/{rama}")
        if cod != 0 or cod2 != 0 or not remoto:
            continue
        remoto = remoto.split()[0]
        if remoto == local:
            continue
        log.info("Hay cambios en GitHub (%s -> %s). Actualizando...", local[:7], remoto[:7])
        subprocess.Popen(["bash", SCRIPT, "actualizar", *sys.argv[1:]], cwd=DIR,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return


async def principal(args):
    w = WsRun(args)
    log.info("wsrun %s en %s (usuario %s). Sala: %s", VERSION, w.host, w.usuario, w.url())
    log.info("Clave para wsrungui: %s", w.clave)
    if args.revisar_cada > 0:
        asyncio.create_task(vigilar_repo(args.revisar_cada))
    os.makedirs(args.descargas, exist_ok=True)
    os.makedirs(args.audio_mix, exist_ok=True)
    os.makedirs(args.camaras, exist_ok=True)
    os.makedirs(args.juegos, exist_ok=True)
    if args.http_puerto > 0:
        try:
            srv = await asyncio.start_server(
                ServidorHttp(args.descargas, w, args.audio_mix, args.proyectos, args.tunel_puerto, args.camaras,
                             args.juegos, args.juegos_max_mb * 1024 * 1024).atender, "0.0.0.0", args.http_puerto)
            log.info("Audios en http://<IP de la PC>:%d/  (carpeta %s)", args.http_puerto, args.descargas)
            asyncio.create_task(srv.serve_forever())
        except OSError as e:
            log.error("No se pudo abrir el servidor HTTP en el puerto %d: %s", args.http_puerto, e)
    await w.correr()


def main():
    p = argparse.ArgumentParser(description="Ejecuta en esta PC las órdenes de wsrungui que llegan por jsonwss")
    p.add_argument("--servidor", default="ws://127.0.0.1:8765", help="jsonwss (por defecto ws://127.0.0.1:8765)")
    p.add_argument("--sala", default="wsrun", help="sala de jsonwss (por defecto wsrun)")
    p.add_argument("--max-salida", type=int, default=1024 * 1024, metavar="BYTES",
                   help="máximo de salida que se manda por comando (por defecto 1 MB)")
    p.add_argument("--columnas", type=int, default=60, help="ancho para comandos que lo usan (por defecto 60)")
    p.add_argument("--revisar-cada", type=int, default=60, metavar="SEG",
                   help="cada cuántos segundos buscar cambios en GitHub (0 = nunca; por defecto 60)")
    p.add_argument("--descargas", default=os.path.join(DIR, "descargas"), metavar="CARPETA",
                   help="dónde se guardan los mp3 (por defecto la carpeta descargas de wsrun)")
    p.add_argument("--http-puerto", type=int, default=8766, metavar="PUERTO",
                   help="puerto del servidor HTTP de audios (0 = apagado; por defecto 8766)")
    p.add_argument("--audio-mix", default=os.path.join(DIR, "audio-mix"), metavar="CARPETA",
                   help="dónde se guardan los audios de audio-mix (por defecto la carpeta audio-mix de wsrun)")
    p.add_argument("--proyectos", default=os.path.join(DIR, "proyectos"), metavar="CARPETA",
                   help="dónde se guardan los proyectos de audio-mix (por defecto la carpeta proyectos de wsrun)")
    p.add_argument("--camaras", default=os.path.join(DIR, "camaras"), metavar="CARPETA",
                   help="dónde se guardan los videos de ipcam (por defecto la carpeta camaras de wsrun)")
    p.add_argument("--juegos", default=os.path.join(DIR, "juegos", "audios"), metavar="CARPETA",
                   help="dónde se guardan los audios de Juegos (por defecto juegos/audios dentro de wsrun)")
    p.add_argument("--juegos-max-mb", type=int, default=1000, metavar="MB",
                   help="cuánto puede ocupar esa carpeta (por defecto 1000 MB; llena, no acepta más)")
    p.add_argument("--tunel-puerto", type=int, default=8770, metavar="PUERTO",
                   help="jsonwss al que se pasa lo que llega por un túnel y no es de audio-mix (0 = nada; por defecto 8770)")
    p.add_argument("--ytdlp", default="yt-dlp", help="programa yt-dlp (por defecto yt-dlp)")
    p.add_argument("--ytdlp-libs", default="/home/ns/openssl/lib", metavar="CARPETAS",
                   help="bibliotecas para yt-dlp, como el alias dlp (por defecto /home/ns/openssl/lib)")
    p.add_argument("--mostrar-clave", action="store_true", help="muestra la clave y sale")
    p.add_argument("--clave-nueva", metavar="CLAVE", help="cambia la clave y sale")
    p.add_argument("--debug", action="store_true", help="registro más detallado")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.clave_nueva:
        guardar_clave(args.clave_nueva)
        print("Clave guardada en", ARCHIVO_CLAVE)
        return
    if args.mostrar_clave:
        print(leer_clave())
        return
    try:
        asyncio.run(principal(args))
    except KeyboardInterrupt:
        log.info("wsrun detenido")


if __name__ == "__main__":
    main()
