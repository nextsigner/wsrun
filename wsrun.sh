#!/bin/bash
# wsrun.sh - Arranca, detiene y actualiza wsrun (el que ejecuta las órdenes de wsrungui).
#
# Uso:
#   ./wsrun.sh iniciar [opciones]     arranca en segundo plano (ej: --sala wsrun)
#   ./wsrun.sh detener                detiene wsrun
#   ./wsrun.sh reiniciar [opciones]   detiene y vuelve a arrancar
#   ./wsrun.sh actualizar [opciones]  detiene, hace git pull y vuelve a arrancar
#   ./wsrun.sh estado                 dice si está corriendo
#   ./wsrun.sh clave                  muestra la clave para wsrungui
#   ./wsrun.sh clave otraclave        cambia la clave (después: reiniciar)
#
# El propio wsrun llama a "actualizar" cuando detecta commits nuevos en GitHub.
#
# Python: el alias p3 de ~/.bash_aliases NO existe dentro de un script, por eso
# acá se usan directamente la ruta y las bibliotecas del Python 3.10 compilado.
# Se pueden cambiar con las variables de entorno WSRUN_PY y WSRUN_LIBS.

PY="${WSRUN_PY:-/home/ns/python310/bin/python3}"
LIBS="${WSRUN_LIBS:-/home/ns/python310/lib:/home/ns/openssl/lib}"
OPCIONES_POR_DEFECTO="--servidor ws://127.0.0.1:8765 --sala wsrun"

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIDFILE="$DIR/wsrun.pid"
LOG="$DIR/wsrun.log"
ARGSFILE="$DIR/wsrun.args"

msg() { echo "$(date '+%Y-%m-%d %H:%M:%S') [wsrun.sh] $*" | tee -a "$LOG"; }

# ¿Es este PID un python ejecutando wsrun.py? (no un editor, ni una terminal)
es_servidor() {
    [ -r "/proc/$1/cmdline" ] || return 1
    local a0 a1
    a0="$(tr '\0' '\n' < "/proc/$1/cmdline" 2>/dev/null | sed -n 1p)"
    a1="$(tr '\0' '\n' < "/proc/$1/cmdline" 2>/dev/null | sed -n 2p)"
    case "$(basename "$a0")" in python*) ;; *) return 1 ;; esac
    [ "$(basename "$a1")" = "wsrun.py" ]
}

# PID del servidor: primero el del archivo, si no, lo busca (ej: arrancado a mano con p3).
pid_servidor() {
    local p
    if [ -f "$PIDFILE" ]; then
        p="$(cat "$PIDFILE")"
        if [ -n "$p" ] && es_servidor "$p"; then
            echo "$p"
            return
        fi
    fi
    for p in $(pgrep -u "$(id -u)" -f "wsrun\.py"); do
        if es_servidor "$p"; then
            echo "$p"
            return
        fi
    done
}

iniciar() {
    if [ -n "$(pid_servidor)" ]; then
        msg "Ya está corriendo (PID $(pid_servidor))."
        return 0
    fi
    # Opciones: las que se pasan, o las de la última vez, o las por defecto.
    if [ "$#" -gt 0 ]; then
        printf '%s\n' "$@" > "$ARGSFILE"
    fi
    local opciones=()
    if [ -f "$ARGSFILE" ]; then
        mapfile -t opciones < "$ARGSFILE"
    else
        read -r -a opciones <<< "$OPCIONES_POR_DEFECTO"
    fi
    if [ ! -x "$PY" ]; then
        msg "ERROR: no encuentro Python en $PY (cambiar WSRUN_PY)."
        return 1
    fi
    cd "$DIR" || return 1
    LD_LIBRARY=/home/ns/python310/lib LD_LIBRARY_PATH="$LIBS" \
        nohup "$PY" "$DIR/wsrun.py" "${opciones[@]}" >> "$LOG" 2>&1 < /dev/null &
    echo $! > "$PIDFILE"
    sleep 1
    if kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
        msg "wsrun arrancado (PID $(cat "$PIDFILE")) con: ${opciones[*]}"
    else
        msg "ERROR: wsrun no arrancó. Ver $LOG"
        rm -f "$PIDFILE"
        return 1
    fi
}

detener() {
    local p
    p="$(pid_servidor)"
    if [ -z "$p" ]; then
        msg "No estaba corriendo."
        rm -f "$PIDFILE"
        return 0
    fi
    msg "Deteniendo wsrun (PID $p)..."
    kill -TERM "$p" 2>/dev/null
    for _ in $(seq 1 20); do
        kill -0 "$p" 2>/dev/null || break
        sleep 0.5
    done
    if kill -0 "$p" 2>/dev/null; then
        msg "No se detuvo a tiempo, se fuerza."
        kill -KILL "$p" 2>/dev/null
    fi
    rm -f "$PIDFILE"
    msg "wsrun detenido."
}

actualizar() {
    # Evita que dos actualizaciones corran a la vez.
    exec 9> "$DIR/.wsrun.lock"
    if ! flock -n 9; then
        msg "Ya hay una actualización en curso."
        return 0
    fi
    detener
    cd "$DIR" || return 1
    msg "git pull..."
    # Sin LD_LIBRARY_PATH: git usa las bibliotecas del sistema, no las del Python compilado.
    if env -u LD_LIBRARY_PATH -u LD_LIBRARY git pull --ff-only >> "$LOG" 2>&1; then
        msg "Código actualizado a $(env -u LD_LIBRARY_PATH git rev-parse --short HEAD)."
    else
        msg "ERROR: git pull falló (¿cambios locales?). Se reinicia con el código anterior."
    fi
    iniciar "$@"
}

case "$1" in
    iniciar)    shift; iniciar "$@" ;;
    detener)    detener ;;
    reiniciar)  shift; detener; iniciar "$@" ;;
    actualizar) shift; actualizar "$@" ;;
    clave)
        shift
        if [ -n "$1" ]; then
            LD_LIBRARY_PATH="$LIBS" "$PY" "$DIR/wsrun.py" --clave-nueva "$1"
        else
            LD_LIBRARY_PATH="$LIBS" "$PY" "$DIR/wsrun.py" --mostrar-clave
        fi ;;
    estado)
        p="$(pid_servidor)"
        if [ -n "$p" ]; then echo "Corriendo (PID $p)"; else echo "Detenido"; fi ;;
    *)
        echo "Uso: $0 {iniciar|detener|reiniciar|actualizar|estado|clave [nueva]} [opciones de wsrun.py]"
        exit 1 ;;
esac
