# MarxuCams

Visor RTSP multicámara de escritorio hecho en **Python**, con **Qt 6 (PySide6)** para la interfaz y **GStreamer** para recibir y decodificar el vídeo. Pensado para vigilar varias cámaras IP desde un solo programa, ya sea en una ventana normal o como *videowall* a pantalla completa.


## Características

- **Hasta 12 cámaras** configurables desde la propia aplicación.
- **Vista simple** (una cámara) y **vista grid** (todas a la vez, en una cuadrícula que se ajusta sola al número de cámaras).
- **Pantalla completa** en ambas vistas, mostrando solo el vídeo.
- **Navegación fluida en pantalla completa:** haz clic en una cámara del grid para verla sola y pulsa `Esc` (o haz clic) para volver al grid.
- **Sub-stream para el grid:** cada cámara puede tener una segunda URL de baja resolución usada solo en la vista grid, lo que reduce mucho el consumo de CPU y red. La vista individual sigue usando el stream principal.
- **Reconexión automática** con espera creciente (2, 5, 10 y 30 s) si la cámara se cae.
- **Watchdog de streams congelados:** detecta cámaras que se quedan colgadas sin dar ningún error y las reconecta.
- **Estado visible sobre cada cámara:** «Conectando…», «Sin señal», «Reconectando en N s…», con borde rojo en caso de error.
- **Proporción de imagen configurable** (Auto, 16:9, 4:3 o cualquier `N:M`), global y por cámara. Útil con cámaras que no declaran bien su proporción real.
- **Transporte RTSP** TCP o UDP.
- **Modo quiosco / videowall:** argumentos de línea de comandos para arrancar directamente en grid y a pantalla completa, y recuerdo de la última sesión.
- **Cursor inteligente:** en pantalla completa se oculta tras unos segundos sin moverlo y reaparece al moverlo.
- **Contraseñas protegidas en pantalla y logs:** las URLs se muestran como `rtsp://usuario:****@host/...`, y el fichero de configuración se guarda con permisos `0600`.

## Requisitos

- Linux (probado en Arch; debería funcionar en cualquier distribución con Qt 6 y GStreamer 1.x).
- Python 3.9 o superior.
- PySide6 (Qt 6).
- GStreamer 1.x con los plugins *base*, *good*, *bad* y *libav*, y los bindings de Python (PyGObject).

### Arch Linux / Manjaro

```bash
sudo pacman -S --needed pyside6 python-gobject gst-python \
    gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-libav
```

> Si tu repositorio no ofrece `pyside6`, usa `pip install PySide6` dentro de un entorno virtual (ver más abajo).

### Debian / Ubuntu

```bash
sudo apt install python3 python3-venv python3-gi python3-gst-1.0 \
    gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad gstreamer1.0-libav
```

PySide6 se instala con `pip`. Hay que crear el entorno con `--system-site-packages` para que Python vea los paquetes de GStreamer instalados con `apt`:

```bash
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
pip install PySide6
```

Si tu distribución empaqueta PySide6 (`python3-pyside6.qtwidgets` y compañía), también puedes usar esos paquetes en lugar de `pip`.

### Comprobar la instalación

```bash
# GStreamer visible desde Python
python3 -c "import gi; gi.require_version('Gst','1.0'); from gi.repository import Gst; print(Gst.version_string())"

# PySide6
python3 -c "import PySide6; print(PySide6.__version__)"

# Plugins imprescindibles para RTSP y H.264
gst-inspect-1.0 rtspsrc
gst-inspect-1.0 avdec_h264
```

## Instalación

```bash
git clone https://github.com/superlinuxero>/marxucams.git
cd marxucams
python3 marxucams.py
```

No necesita instalación adicional: es un único fichero.

## Primeros pasos

1. Abre el programa y pulsa **Configuración**.
2. Pulsa **Añadir cámara** y rellena el nombre y la URL RTSP. Opcionalmente, indica la URL del sub-stream para el grid y el aspecto.
3. Acepta, y haz **doble clic** sobre una cámara de la lista para verla, o pulsa **Vista Grid** para ver todas.

### Ejemplos de URL RTSP

Las rutas dependen del fabricante; consulta el manual de tu cámara. Algunos patrones habituales:

| Fabricante | Stream principal | Sub-stream |
|---|---|---|
| Hikvision | `rtsp://usuario:clave@192.168.1.10:554/Streaming/Channels/101` | `.../Streaming/Channels/102` |
| Dahua / Amcrest | `rtsp://usuario:clave@192.168.1.10:554/cam/realmonitor?channel=1&subtype=0` | `...&subtype=1` |
| Genérica | `rtsp://usuario:clave@192.168.1.10:554/stream1` | `.../stream2` |

> Si la contraseña contiene caracteres especiales, codifícalos en la URL (por ejemplo `@` → `%40`).

Para comprobar que una URL funciona antes de añadirla:

```bash
gst-launch-1.0 playbin uri="rtsp://usuario:clave@192.168.1.10:554/stream1"
```

## Uso

### Controles

| Acción | Cómo |
|---|---|
| Ver una cámara | Doble clic en la lista |
| Cambiar de cámara | Botones **Anterior / Siguiente**, o las flechas `←` `→` |
| Vista grid | Botón **Vista Grid** |
| Abrir una cámara desde el grid | Clic sobre su tarjeta (o doble clic en la lista) |
| Pantalla completa | `F11` o botón **Pantalla completa** |
| Salir de pantalla completa | `Esc` o `F11` |
| Cambiar de cámara en pantalla completa (vista simple) | `←` `→`, `A` `D` o `RePág` `AvPág` |
| Salir de pantalla completa (vista simple) | Doble clic sobre el vídeo |
| Detener | Botón **Detener** |

**Flujo en pantalla completa con grid:** si abres una cámara desde el grid a pantalla completa, `Esc`, `F11` o un clic sobre el vídeo te devuelven al grid a pantalla completa. Desde el grid, `Esc` sale a la ventana principal. Después de abrir una cámara, los clics durante el primer medio segundo se ignoran para evitar que un doble clic te devuelva al grid al instante.

### Línea de comandos

| Opción | Descripción |
|---|---|
| `--grid` | Arranca en vista grid |
| `-c N`, `--camera N` | Arranca con la cámara número N, o por nombre (exacto o parcial) |
| `-f`, `--fullscreen` | Arranca en pantalla completa (sin mostrar antes la ventana principal) |
| `--transport tcp\|udp` | Fuerza el transporte RTSP |
| `--aspect auto\|16:9\|4:3` | Fuerza la proporción global de la imagen |

```bash
python3 marxucams.py                      # retoma la última sesión (si había algo reproduciéndose)
python3 marxucams.py --grid --fullscreen  # videowall
python3 marxucams.py -c 2 -f              # cámara nº 2 a pantalla completa
python3 marxucams.py -c "garaje" -f       # por nombre
python3 marxucams.py --transport udp --aspect 4:3
```

Sin argumentos, el programa recuerda la vista, el transporte, el aspecto y la última cámara. Si lo cerraste mientras reproducía algo, arranca reproduciéndolo de nuevo; si pulsaste **Detener** antes de salir, arranca en reposo.

### Modo quiosco (arranque automático)

Para que se abra solo al iniciar sesión como videowall, crea `~/.config/autostart/marxucams.desktop`:

```ini
[Desktop Entry]
Type=Application
Name=MarxuCams
Exec=python3 /ruta/a/marxucams.py --grid --fullscreen
```

Si usas un entorno virtual, pon en `Exec` la ruta de su intérprete (`/ruta/a/.venv/bin/python`).

## Configuración

Los ficheros se guardan en `~/.config/MarxuCams/` (respeta `XDG_CONFIG_HOME`):

| Fichero | Contenido |
|---|---|
| `cameras.json` | Lista de cámaras |
| `settings.json` | Última sesión (vista, transporte, aspecto, cámara) |

Puedes usar otra carpeta, por ejemplo para una instalación portable, con la variable de entorno `MARXUCAMS_CONFIG_DIR`:

```bash
MARXUCAMS_CONFIG_DIR=./config python3 marxucams.py
```

### Formato de `cameras.json`

```json
[
  {
    "name": "Entrada",
    "url": "rtsp://usuario:clave@192.168.1.10:554/Streaming/Channels/101",
    "url_grid": "rtsp://usuario:clave@192.168.1.10:554/Streaming/Channels/102",
    "aspect": "16:9"
  },
  {
    "name": "Garaje",
    "url": "rtsp://usuario:clave@192.168.1.11:554/stream1"
  }
]
```

| Campo | Obligatorio | Descripción |
|---|---|---|
| `name` | No (por defecto «Cámara») | Nombre mostrado |
| `url` | Sí | Stream principal, usado en la vista individual |
| `url_grid` | No | Sub-stream de baja resolución para el grid. Si falta, el grid usa `url` reducida a 640 px de ancho |
| `aspect` | No | `"auto"`, `"16:9"`, `"4:3"` o cualquier `"N:M"`. Si falta, manda el selector global |

### Proporción de imagen

Muchas cámaras no indican su proporción real, o la resolución no se corresponde con la imagen. Por eso MarxuCams **dibuja** la imagen en la proporción que elijas, sin fiarse de lo que declara el stream. La imagen se estira o encoge a ese formato y, si el hueco tiene otra forma, se centra con barras negras.

Hay dos niveles: el selector **Aspecto** de la ventana principal (global) y la columna **Aspecto** de cada cámara en Configuración. La de la cámara manda sobre la global; **Auto** en una cámara respeta lo que emite el stream.

> Si una cámara ya emite en la proporción correcta y la fuerzas a otra, saldrá deformada. Por eso el valor por defecto es **Auto**.

### Ajustes avanzados

Están como constantes al principio de `marxucams.py` (y en la clase `GstPlayer`):

| Constante | Por defecto | Descripción |
|---|---|---|
| `MAX_CAMS` | `12` | Número máximo de cámaras |
| `GRID_SCALE_WIDTH` | `640` | Ancho al que se reduce una cámara en el grid cuando no tiene `url_grid` |
| `CURSOR_HIDE_S` | `3.0` | Segundos sin mover el ratón para ocultar el cursor en pantalla completa |
| `GstPlayer.RETRY_DELAYS_MS` | `2000, 5000, 10000, 30000` | Esperas entre reintentos de reconexión |
| `GstPlayer.STALL_RUNNING_S` | `8.0` | Segundos sin frames para dar por congelada una cámara que iba bien |
| `GstPlayer.STALL_FIRST_FRAME_S` | `20.0` | Segundos sin ningún frame desde la conexión para dar el intento por fallido |

## Rendimiento

Con muchas cámaras, el consumo de CPU lo marcan la decodificación y el dibujado. Algunas pautas:

- **Configura `url_grid`** con el sub-stream de cada cámara: es lo que más ayuda.
- Si no hay sub-stream, baja `GRID_SCALE_WIDTH`.
- Prefiere **TCP**, salvo que tu red sea fiable y necesites menor latencia con UDP.
- Muchas cámaras limitan el número de sesiones RTSP simultáneas. Al abrir una cámara desde el grid, los streams del grid se detienen y se reconectan al volver, para no duplicar conexiones.

## Solución de problemas

| Síntoma | Posible causa y solución |
|---|---|
| «No se pudo crear playbin» | Falta `gst-plugins-base` (o los bindings de GStreamer). Revisa la sección de instalación. |
| Se queda en «Conectando…» o no hay imagen | Prueba la URL con `gst-launch-1.0 playbin uri=...`. Comprueba usuario, contraseña, puerto y ruta del stream. |
| Conecta pero la imagen es negra o no hay vídeo | Faltan decodificadores: instala `gst-libav` y `gst-plugins-bad` (`gst-inspect-1.0 avdec_h264`). |
| Funciona con TCP pero no con UDP | Un cortafuegos o la red bloquea UDP: usa TCP. |
| La imagen sale deformada o estirada | Ajusta el **Aspecto** (global o de esa cámara). |
| Una cámara se reconecta continuamente | Puede estar al límite de sesiones simultáneas. Usa `url_grid` para el grid. |
| «Sin señal» en una cámara que antes iba bien | El watchdog la reconecta solo; si persiste, comprueba la cámara y la red. |

## Limitaciones conocidas

- El **audio está desactivado**: solo se decodifica el vídeo.
- Las URLs, con sus contraseñas, se guardan **en texto claro** en `cameras.json` (con permisos `0600`).
- No hay grabación, detección de movimiento ni control PTZ.
- La decodificación es por software (CPU). La decodificación por hardware y el renderizado directo en GPU son mejoras posibles.
- En Wayland, algunos compositores ignoran la petición de ventana «siempre encima» de la pantalla completa; el programa no captura el teclado de forma global para evitar problemas.

## Estructura del proyecto

```
marxucams/
├── marxucams.py   # toda la aplicación
└── README.md
```

Componentes principales de `marxucams.py`:

- `GstPlayer`: un pipeline GStreamer por cámara (reconexión, watchdog, estado).
- `MultiGstPlayer`: gestiona los pipelines de la vista grid.
- `VideoWidget`: dibuja los frames, con proporción forzada y texto de estado.
- `FullscreenWindow`: ventana de pantalla completa, simple o grid.
- `ConfigDialog`: edición de cámaras.
- `MainWindow`: ventana principal y lógica de vistas.

