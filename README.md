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
| `--revisar-cada 60` | Cada cuántos segundos buscar cambios en GitHub (0 = nunca) |

## Seguridad

Cualquiera que pueda mandar órdenes a wsrun **maneja la PC** con el usuario que
lo corre. Por eso:

- La primera vez se crea una **clave** en `wsrun.clave` (no se sube a GitHub).
- La clave **nunca viaja**: wsrungui firma cada orden con
  `md5(clave|nonce|id|comando)` y wsrun la comprueba. Una orden copiada no se
  puede repetir (cada id sirve una sola vez) ni modificar.
- Lo que **sí** ven todos los de la sala `wsrun` son los comandos y su salida
  (jsonwss reenvía todo a todos). No ejecutes nada que muestre contraseñas.
- No correr wsrun como root.

## Protocolo

wsrungui → wsrun (clave `"wsrungui"`):

```json
{"wsrungui": "hola"}
{"wsrungui": "ejecutar", "id": "k3x9", "cmd": "ls -la", "firma": "md5(clave|nonce|k3x9|ls -la)"}
{"wsrungui": "cancelar", "id": "k3x9", "firma": "md5(clave|nonce|cancelar|k3x9)"}
```

wsrun → wsrungui (clave `"wsrun"`):

```json
{"wsrun": "estado", "host": "macmini", "usuario": "ns", "cwd": "/home/ns", "nonce": "…", "version": "1.0", "corriendo": []}
{"wsrun": "inicio", "id": "k3x9", "cmd": "ls -la", "cwd": "/home/ns"}
{"wsrun": "salida", "id": "k3x9", "texto": "total 48\n…"}
{"wsrun": "fin", "id": "k3x9", "codigo": 0, "cwd": "/home/ns", "segundos": 0.02, "truncado": false}
{"wsrun": "error", "id": "k3x9", "detalle": "Firma incorrecta: revisá la clave en wsrungui"}
```

`codigo` negativo = cortado por una señal (por ejemplo -15 al cancelar).
