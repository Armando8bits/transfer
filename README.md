# transfer

Transferencia de archivos grandes entre dos equipos de la misma red local (WiFi o cable), con reintentos automáticos y reanudación desde el último byte recibido.

Usa solo la biblioteca estándar de Python 3.8 o superior. No hay que instalar paquetes.

## Requisitos

- **Receptor:** cualquier equipo con Python 3 (en Linux Mint y Ubuntu viene instalado).
- **Emisor:** cualquier equipo con Python 3 (en Windows, instalado desde python.org o Microsoft Store).
- Los dos equipos deben estar en la **misma red** (mismo router).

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

El emisor muestra `Todo enviado correctamente.` Los archivos quedan en la carpeta indicada en `--dir`.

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

## Recomendaciones para transferencias largas

- Deja el receptor y el emisor **enchufados** y sin suspensión.
- En Linux, el ahorro de energía del WiFi puede cortar la conexión, sobre todo en laptops antiguas. Desactívalo:
  ```bash
  sudo sed -i 's/wifi.powersave = 3/wifi.powersave = 2/' /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf
  sudo systemctl restart NetworkManager
  ```
  Verifica con `iwconfig 2>/dev/null | grep -i power`: debe decir `Power Management:off`.
- Si puedes, conecta el receptor al router con **cable**. Es más estable y más rápido.
- Si la copia es muy lenta, evita descargas o streaming pesado en la misma red durante la transferencia.
- Al terminar, comprueba la integridad del `.zip` antes de borrar el original:
  ```bash
  unzip -t ~/Descargas/archivo.zip
  ```
  Debe decir `No errors detected`.

## Solución de problemas

| Mensaje | Causa probable | Qué hacer |
|---|---|---|
| `codigo incorrecto, conexion rechazada` (receptor) | El código del emisor no coincide. | Revisa el código que muestra el receptor. |
| `[~] Conexion perdida ... Reintento N` | Se cortó la red o el receptor no responde. | Espera. Si no se recupera, revisa la red y el ahorro de energía. |
| `[!] ... se agotaron los reintentos` | Se usó `--max-retries` y se alcanzó el límite. | Vuelve a ejecutar el mismo comando. |
| `[!] ... ya existe en destino y es mas grande` | Ya hay un archivo con ese nombre, más grande que el original. | Renombra o mueve el archivo existente. |
| `[!] ... el receptor aun esta cerrando la conexion anterior` | Un envío anterior sigue activo en el receptor. | Espera unos segundos. El emisor reintenta solo. |
| El emisor no conecta (`timed out`, `refused`) | IP incorrecta, puerto distinto o firewall. | Verifica la IP con `hostname -I` en Linux. Si el firewall está activo, permite el puerto: `sudo ufw allow 5001/tcp`. |
| `UnicodeEncodeError` al imprimir | Versión antigua del script. | Usa la versión actual (usa `[OK]` en lugar de símbolos). |

## Pruebas

```bash
python -m unittest -v test_transfer
```

Las pruebas levantan un receptor real en localhost y cubren: envío completo, reanudación tras un corte, completar un parcial de `scp`, omitir archivos ya completos, rechazo de código incorrecto y bloqueo de rutas fuera del destino. Tardan unos segundos.

## Limitaciones

- Solo funciona dentro de la **red local**. No atraviesa internet ni NAT.
- El código de acceso protege la transferencia, pero el tráfico **no está cifrado**. Úsalo solo en redes de confianza.
- El receptor atiende un archivo a la vez por nombre. Si envías el mismo nombre dos veces al mismo tiempo, el segundo recibe `busy` y reintenta.
- Los archivos se guardan con su nombre original. No hay control de versiones ni de sobrescritura.

## Alternativas

Si no quieres usar Python, también funcionan `scp` o `sftp` con OpenSSH (incluido en Windows 10/11 y en Linux). Sin embargo, `scp` no puede reanudar: si se corta, empieza desde cero. Con `sftp` puedes usar `reput` para continuar.
