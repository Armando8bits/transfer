# transfer

Transferencia de archivos grandes entre dos equipos de la misma red local (WiFi o cable), con reintentos automáticos, reanudación desde el último byte recibido, verificación de integridad (SHA-256) y bloqueo de suspensión durante la copia.

Usa solo la biblioteca estándar de Python 3.8 o superior. No hay que instalar paquetes.

## Requisitos

- **Receptor:** cualquier equipo con Python 3 (en Linux Mint y Ubuntu viene instalado).
- **Emisor:** cualquier equipo con Python 3 (en Windows, instalado desde python.org o Microsoft Store).
- Los dos equipos deben estar en la **misma red** (mismo router) y tener **la misma versión** de `main.py`.
- Opcional, para verificar RAR por completo: `unrar` o `7z` (en Mint: `sudo apt install unrar`).

## Inicio rápido

### 1. En el equipo que recibe (Linux)

```bash
python3 main.py receive --dir ~/Descargas
```

Se mostrará algo como:

```
 IP: 192.168.1.50   Puerto: 5001   Codigo: 482913
```

Anota la **IP** y el **código**. Deja esta terminal abierta mientras se transfiere.

### 2. En el equipo que envía (Windows, PowerShell)

Un archivo:

```powershell
python main.py send 192.168.1.50 --code 482913 "C:\Users\Usuario\Downloads\archivo.zip"
```

Una carpeta completa (se conserva su estructura):

```powershell
python main.py send 192.168.1.50 --code 482913 "C:\Users\Usuario\Videos\mi_carpeta"
```

Varios elementos a la vez:

```powershell
python main.py send 192.168.1.50 --code 482913 "C:\ruta\a.zip" "C:\ruta\carpeta"
```

Las rutas con espacios deben ir entre comillas.

### 3. Al terminar

El emisor muestra una tabla con las estadísticas y `Todo enviado correctamente.` Los archivos quedan en la carpeta indicada en `--dir`. Al detener el receptor con `Ctrl+C` también muestra su propia tabla de la sesión.

## Opciones

### `receive`

| Opción | Por defecto | Descripción |
|---|---|---|
| `--dir RUTA` | `~/Descargas` | Carpeta donde se guardan los archivos. Se crea si no existe. |
| `--port N` | `5001` | Puerto TCP en el que escucha. |
| `--code CODIGO` | aleatorio de 6 dígitos | Código de acceso. Si no se indica, se genera uno nuevo cada vez. |

### `send`

| Opción | Por defecto | Descripción |
|---|---|---|
| `host` | (obligatorio) | IP del equipo receptor. |
| `paths` | (obligatorio) | Uno o más archivos o carpetas. |
| `--code CODIGO` | (obligatorio) | Código que muestra el receptor. |
| `--port N` | `5001` | Debe coincidir con el del receptor. |
| `--max-retries N` | `0` | Número de reintentos por archivo. `0` = reintentar sin límite. |

## Cómo funciona la reanudación

- El receptor escribe en un archivo temporal `nombre.part`. Solo lo renombra al nombre final cuando llega completo y se escribe a disco (`fsync`).
- Si la conexión se corta, el emisor espera 5 segundos, se reconecta y continúa desde el último byte recibido. Mientras se reintenta, muestra `[~] Conexion perdida ... Reintento N`.
- Si vuelves a ejecutar el mismo comando, los archivos ya completos se omiten (`[=] ... ya estaba completo`).
- Si en la carpeta destino existe un archivo con el mismo nombre que está **incompleto** (por ejemplo, dejado por `scp` o `sftp`), el receptor lo toma como parcial y continúa desde ahí.
- Si el archivo destino existe, es **más grande** que el original y no hay `.part`, la transferencia se rechaza para no sobrescribir nada.

Para cancelar con seguridad, usa `Ctrl+C` en el emisor. Vuelve a ejecutar el mismo comando para continuar.

## Verificación de integridad

Al terminar cada archivo ocurren dos comprobaciones.

**1. Copia íntegra (SHA-256).** Antes de enviar, el emisor calcula el hash del archivo. Al terminar, el receptor calcula el hash del archivo recibido y lo compara.

- Si coincide: se muestra `verificado SHA-256` en la tabla.
- Si no coincide: el archivo recibido se guarda como `nombre.corrupto` y **no** se da por bueno. El emisor vuelve a enviar el archivo desde cero.

**2. Estructura del archivo.**

- **ZIP:** se comprueba el CRC de cada entrada con `zipfile` (biblioteca estándar). Si la copia es íntegra pero el ZIP tiene una entrada dañada, significa que el original ya venía dañado.
- **RAR:** se comprueba la cabecera. Si existe `unrar` o `7z`, también se ejecuta su prueba de integridad. Sin esas herramientas solo se valida la cabecera, y el receptor lo indica en pantalla.
- Otros tipos de archivo no se validan en su contenido, pero sí se verifican con SHA-256.

**Tiempo extra:** el emisor lee cada archivo una vez más antes de enviarlo, y el receptor lo lee al terminar. Con archivos muy grandes, esto puede sumar varios minutos por equipo.

## Estadísticas

Al final de un envío, el emisor muestra una fila por archivo y un total:

```
  archivo          tamano   transf.     tiempo          media  nota
  datos.zip       8.0 MB    8.0 MB      0 s         85.1 MB/s  verificado SHA-256
  Total: 8.0 MB en 0 s, media 85.1 MB/s
```

- **tamano:** tamaño del archivo original.
- **transf.:** bytes enviados en esta sesión. Si el archivo se reanudó, solo cuenta lo transferido en esta ejecución.
- **tiempo:** incluye las pausas por reconexión.
- **media:** bytes transferidos entre el tiempo total.
- **nota:** `verificado SHA-256`, `reconexiones: N`, `omitido (ya estaba)` o `FALLIDO: motivo`.

El receptor muestra, al terminar cada archivo, su tamaño, tiempo y velocidad media. Al detenerlo con `Ctrl+C` muestra la misma tabla para la sesión.

Durante la transferencia, tanto el emisor como el receptor muestran el porcentaje, la velocidad y el tiempo restante.

## Bloqueo de suspensión

Mientras dura una transferencia, el programa intenta impedir que el equipo se suspenda:

- **Windows:** mantiene el sistema y la pantalla encendidos (`SetThreadExecutionState`).
- **Linux:** bloquea la suspensión y la inactividad con `systemd-inhibit`.

Al iniciar, `main.py` comprueba si puede hacerlo:

- **Si puede:** lo indica y continúa.
- **Si no puede:** avisa que la responsabilidad de desactivar la suspensión es del usuario y pregunta:

  ```
  Ya lo configuraste? [S/N]:
  ```

  - `S`: confirma que ya desactivó la suspensión y continúa.
  - `N`: continúa, pero recuerda que debe estar atento a evitar suspensiones en **ambos** equipos durante la transferencia.

Si no hay una terminal interactiva, continúa mostrando solo la advertencia.

El bloqueo solo dura mientras hay una transferencia activa. Además, el WiFi de algunas laptops se duerme por ahorro de energía, y eso corta la copia aunque el equipo no se suspenda. Ver [Recomendaciones](#recomendaciones-para-transferencias-largas).

## Recomendaciones para transferencias largas

- Deja los dos equipos **enchufados a la corriente**.
- En Linux, el ahorro de energía del WiFi puede cortar la conexión, sobre todo en laptops antiguas. Desactívalo:
  ```bash
  sudo sed -i 's/wifi.powersave = 3/wifi.powersave = 2/' /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf
  sudo systemctl restart NetworkManager
  ```
  Verifica con `iwconfig 2>/dev/null | grep -i power`: debe decir `Power Management:off`.
- Si puedes, conecta el receptor al router con **cable**. Es más estable y más rápido.
- Si la copia es muy lenta, evita descargas o streaming pesado en la misma red durante la transferencia.
- Al terminar, revisa el resumen. Puedes verificar también el `.zip` a mano:
  ```bash
  unzip -t ~/Descargas/archivo.zip
  ```
  Debe decir `No errors detected`.

## Solución de problemas

| Mensaje | Causa probable | Qué hacer |
|---|---|---|
| `codigo incorrecto, conexion rechazada` (receptor) | El código del emisor no coincide. | Revisa el código que muestra el receptor. |
| `[~] Conexion perdida ... Reintento N` | Se cortó la red, el receptor no responde o falló la verificación. | Espera. Si no se recupera, revisa la red y el ahorro de energía. |
| `[X] ... SHA-256 NO coincide. Guardado como ...corrupto` | La copia llegó alterada. El emisor reintenta solo. | Espera el reintento. Puedes borrar el `.corrupto` cuando la copia termine bien. |
| `[!] ... ZIP con entrada danada` o `RAR danado` | El archivo original ya venía dañado (la copia es igual al original). | Vuelve a generar o descargar el archivo original. |
| `[!] ... se agotaron los reintentos` | Se usó `--max-retries` y se alcanzó el límite. | Vuelve a ejecutar el mismo comando. |
| `[!] ... ya existe en destino y es mas grande` | Ya hay un archivo con ese nombre, más grande que el original. | Renombra o mueve el archivo existente. |
| `[!] ... el receptor aun esta cerrando la conexion anterior` | Un envío anterior sigue activo en el receptor. | Espera unos segundos. El emisor reintenta solo. |
| El emisor no conecta (`timed out`, `refused`) | IP incorrecta, puerto distinto o firewall. | Verifica la IP con `hostname -I` en Linux. Si el firewall está activo, permite el puerto: `sudo ufw allow 5001/tcp`. |
| `[!] No se pudo bloquear la suspension` | El sistema no permitió bloquear la suspensión. | Desactívala manualmente en ambos equipos y responde `S`. |

## Pruebas

```bash
python -m unittest -v test_transfer
```

Las pruebas levantan un receptor real en localhost y cubren: envío completo, reanudación tras un corte, completar un parcial de `scp`, omitir archivos ya completos, rechazo de código incorrecto, bloqueo de rutas fuera del destino, verificación SHA-256 (aceptar y descartar) y validación de ZIP y RAR. Tardan unos segundos.

## Limitaciones

- Solo funciona dentro de la **red local**. No atraviesa internet ni NAT.
- El código de acceso protege la transferencia, pero el tráfico **no está cifrado**. Úsalo solo en redes de confianza.
- El receptor atiende un archivo a la vez por nombre. Si envías el mismo nombre dos veces al mismo tiempo, el segundo recibe `busy` y reintenta.
- Los archivos se guardan con su nombre original. No hay control de versiones ni de sobrescritura.
- La verificación de RAR completa requiere `unrar` o `7z`.
- El bloqueo de suspensión en Linux no se ha comprobado si también impide que la pantalla se apague.

## Alternativas

Si no quieres usar Python, también funcionan `scp` o `sftp` con OpenSSH (incluido en Windows 10/11 y en Linux). Sin embargo, `scp` no puede reanudar: si se corta, empieza desde cero. Con `sftp` puedes usar `reput` para continuar. Estas alternativas no verifican la integridad ni bloquean la suspensión.
