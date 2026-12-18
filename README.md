# wsrun

Ejecuta en la PC los comandos que llegan desde la app
[wsrungui](https://github.com/nextsigner/wsrungui) de Runik, a través de
[jsonwss](https://github.com/nextsigner/jsonwss).

```
wsrungui (celular, Runik)  ──JSON──>  jsonwss (sala "wsrun")  ──JSON──>  wsrun (PC)
                           <──salida──                         <──salida──  bash
```

- Un solo archivo: `wsrun.py`. Solo biblioteca estándar de **Python 3.10+** (no hace falta `pip`).
- Se conecta a jsonwss como un cliente más: `ws://127.0.0.1:8765/wsrun`.
- Cada orden corre con `bash` en la carpeta actual. `cd` funciona: la carpeta queda para la orden siguiente.
- La salida (pantalla y errores) se manda mientras va saliendo; hasta 1 MB por comando.
- Los comandos no tienen teclado: lo que pida escribir algo (`sudo` con contraseña, `nano`, `top`) no sirve. Para cortar uno que no termina está el botón **Cancelar** de wsrungui.
- Si se corta jsonwss, wsrun se reconecta solo.
- **Descargas de audio:** cuando en el celular se copia una url (por ejemplo de
  YouTube), wsrungui se la manda a wsrun, que la baja como **mp3 con yt-dlp** en
  la carpeta `descargas/` y la sirve por HTTP en `http://IP-de-la-PC:8766/`
  para que wsrungui la reproduzca. Desde un navegador, `http://IP-de-la-PC:8766/`
  muestra la lista.

## yt-dlp

wsrun llama a `yt-dlp` igual que el alias `dlp`: con
`LD_LIBRARY_PATH=/home/ns/openssl/lib`. Hace falta `ffmpeg` para pasar a mp3.
Se descarga solo el video de la url (si es de una lista, no baja la lista entera).
Si el firewall está activo: `sudo ufw allow 8766/tcp`.

## Instalar en la PC (Lubuntu 16.04, usuario ns)

```bash
cd /home/ns
git clone https://github.com/nextsigner/wsrun
cd wsrun
./wsrun.sh iniciar        # arranca en segundo plano con el Python 3.10 compilado
./wsrun.sh clave          # muestra la clave para cargar en wsrungui
```

O a mano, con el alias: `p3 wsrun.py`

Para que arranque solo al prender la PC (después de jsonwss), con `crontab -e`:

```
@reboot sleep 30 && /home/ns/wsrun/wsrun.sh iniciar
```

## Manejo

```bash
./wsrun.sh estado
./wsrun.sh detener
./wsrun.sh reiniciar
./wsrun.sh actualizar        # detiene, git pull, arranca
./wsrun.sh clave             # ver la clave
./wsrun.sh clave otraclave   # cambiarla (después: ./wsrun.sh reiniciar)
tail -f wsrun.log
```

Como jsonwss, wsrun revisa GitHub cada 60 segundos y, si hay un commit nuevo,
se detiene, hace `git pull` y vuelve a arrancar.

Opciones de `wsrun.py`:

| Opción | Qué hace |
|--------|----------|
| `--servidor ws://IP:puerto` | Dónde está jsonwss (por defecto `ws://127.0.0.1:8765`) |
| `--sala wsrun` | Sala de jsonwss (por defecto `wsrun`; tiene que ser la misma que en wsrungui) |
| `--max-salida 1048576` | Máximo de salida por comando, en bytes |
| `--descargas CARPETA` | Dónde se guardan los mp3 (por defecto `descargas/` dentro de wsrun) |
| `--http-puerto 8766` | Puerto del servidor HTTP de audios (0 = apagado) |
| `--proyectos CARPETA` | Dónde se guardan los proyectos de audio-mix (por defecto `proyectos/` dentro de wsrun) |
| `--tunel-puerto 8770` | jsonwss al que se pasa lo que llega por ngrok y no es de audio-mix (0 = nada) |
| `--ytdlp yt-dlp` | Programa yt-dlp (ruta completa si no está en el PATH) |
| `--ytdlp-libs /home/ns/openssl/lib` | Bibliotecas para yt-dlp, como el alias `dlp` |
| `--revisar-cada 60` | Cada cuántos segundos buscar cambios en GitHub (0 = nunca) |

## Proyectos de audio-mix

El servidor HTTP también guarda los proyectos de
[audio-mix](https://github.com/nextsigner/audio-mix), cada uno en su carpeta:
`proyectos/<nombre>/proyecto.json` más la pista y las voces.

| Pedido | Qué hace |
|---|---|
| `GET /mix/estado` | `{"wsrun", "host", "nonce"}` (sin firma) |
| `GET /mix/audios` | Lista de `descargas/` |
| `GET /mix/audio/<nombre>` | Baja un audio de `descargas/` |
| `PUT /mix/audio/<nombre>` | Suma un audio a `descargas/` (nunca reemplaza otro). Lo que no es mp3, wav ni flac se pasa a mp3 con `ffmpeg`. Responde `{"nombre", "convirtiendo"}` |
| `GET /mix/conversion/<nombre>` | `{"estado": "convirtiendo"}`, `"listo"` o el error |
| `GET /mix/proyectos` | Lista de proyectos |
| `GET /mix/proyecto/<nombre>` | Archivos de un proyecto, con su tamaño |
| `GET` o `PUT /mix/proyecto/<nombre>/<archivo>` | Baja o guarda un archivo (hasta 500 MB) |

Todos, salvo `estado`, llevan las cabeceras `X-Id` (uno distinto por pedido) y
`X-Firma` = `md5(clave|nonce|id|mix|METODO|ruta)`, con la ruta sin codificar.

### Desde internet (ngrok)

El túnel tiene que apuntar al puerto de wsrun: `ngrok http 8766`, en lugar de 8770. Por el túnel,
wsrun atiende solo `/mix/`, siempre con firma, y **pasa todo lo demás a jsonwss en el puerto 8770**
(los juegos siguen funcionando con la misma dirección). La lista de audios de `descargas/` y los
comandos no quedan a la vista desde internet.

## Seguridad

Cualquiera que pueda mandar órdenes a wsrun **maneja la PC** con el usuario que
lo corre. Por eso:

- La primera vez se crea una **clave** en `wsrun.clave` (no se sube a GitHub).
- La clave **nunca viaja**: wsrungui firma cada orden con
  `md5(clave|nonce|id|comando)` y wsrun la comprueba. Una orden copiada no se
  puede repetir (cada id sirve una sola vez) ni modificar.
- Lo que **sí** ven todos los de la sala `wsrun` son los comandos y su salida
  (jsonwss reenvía todo a todos). No ejecutes nada que muestre contraseñas.
- El servidor HTTP de audios no pide clave: cualquiera de la red local puede
  escuchar o bajar los mp3 de `descargas/` (solo esa carpeta).
- No correr wsrun como root.

## Protocolo

wsrungui → wsrun (clave `"wsrungui"`):

```json
{"wsrungui": "hola"}
{"wsrungui": "ejecutar", "id": "k3x9", "cmd": "ls -la", "firma": "md5(clave|nonce|k3x9|ls -la)"}
{"wsrungui": "cancelar", "id": "k3x9", "firma": "md5(clave|nonce|cancelar|k3x9)"}
{"wsrungui": "descargar", "id": "d1", "url": "https://youtu.be/…", "firma": "md5(clave|nonce|d1|descargar|url)"}
{"wsrungui": "lista"}
{"wsrungui": "borrar", "nombre": "tema [id].mp3", "firma": "md5(clave|nonce|borrar|nombre)"}
```

wsrun → wsrungui (clave `"wsrun"`):

```json
{"wsrun": "estado", "host": "macmini", "usuario": "ns", "cwd": "/home/ns", "nonce": "…", "version": "1.0", "corriendo": []}
{"wsrun": "inicio", "id": "k3x9", "cmd": "ls -la", "cwd": "/home/ns"}
{"wsrun": "salida", "id": "k3x9", "texto": "total 48\n…"}
{"wsrun": "fin", "id": "k3x9", "codigo": 0, "cwd": "/home/ns", "segundos": 0.02, "truncado": false}
{"wsrun": "error", "id": "k3x9", "detalle": "Firma incorrecta: revisá la clave en wsrungui"}
{"wsrun": "descarga", "id": "d1", "url": "…", "estado": "progreso", "porcentaje": 45.3}
{"wsrun": "descarga", "id": "d1", "url": "…", "estado": "listo", "archivo": "Tema [id].mp3"}
{"wsrun": "descarga", "id": "d1", "url": "…", "estado": "error", "detalle": "ERROR: …"}
{"wsrun": "lista", "archivos": [{"nombre": "Tema [id].mp3", "bytes": 4100000, "fecha": 1797293877}]}
```

El estado trae `"http": 8766`: el audio está en `http://IP-de-la-PC:8766/<nombre con encodeURIComponent>`.

`codigo` negativo = cortado por una señal (por ejemplo -15 al cancelar).
