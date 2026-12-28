# funes

> «Más recuerdos tengo yo solo que los que habrán tenido todos los hombres
> desde que el mundo es mundo.» — Borges, *Funes el memorioso*

Claude Code borra los transcripts de sesión a los ~30 días. **funes** los
guarda todos en un archivo SQLite local, con búsqueda de texto completo que
encuentra la razón de una decisión y no solo el dump de config de al lado.

```bash
uv run funes demo
```

Todos los `uv run funes ...` de acá corren desde el checkout; desde otro lugar,
agregá `--project <checkout>` (`uv run --project ~/src/funes funes demo`).

La demo corre sobre transcripts sintéticos en un directorio temporal, que borra
al terminar (`--keep` lo deja). No lee ni escribe tus perfiles, tu archivo ni
tus backups, y no instala nada. En cinco pasos verificados muestra una decisión
encontrada como mensaje entero aunque el dump de configuración de otra sesión
iguala la búsqueda; un registro partido
entre dos syncs archivado una sola vez; el transcript borrado y la decisión
encontrada igual; un backup restaurado en otra carpeta que da la misma
respuesta, con la misma sesión y mensaje; y un backup de un archivo dañado
rechazado mientras la última copia buena queda.

[Read in English](README.md).

## Una pregunta, tres formas

```bash
uv run funes search "session AND cache AND redis"       # un snippet por sesión: dónde mirar
uv run funes recall "session AND cache AND redis"       # mensajes enteros de las mejores sesiones: la respuesta
uv run funes refs owner/repo#123                         # sesiones que mencionan un issue o PR
```

- `search` rankea un snippet bm25 por sesión. bm25 premia las líneas cortas y
  densas, así que el mejor snippet suele ser un dump JSON: tomalo como puntero.
- `recall` devuelve los mejores mensajes de las mejores sesiones (`--sessions`,
  `--k`), con los dumps abajo, en orden cronológico, cortados en `--max-chars`
  (1200; `0` para mensajes enteros) con un marcador visible. `--session
  <prefijo>` entra en una sesión; un prefijo que nombra varias se rechaza
  mostrando las candidatas.
- `refs` encuentra URLs de GitHub y `owner/repo#N` exactos, que la búsqueda de
  texto no puede (parte `#10` e `issues/10`).
- Cada resultado da el id de sesión, el proyecto y la fecha. Una sesión
  principal trae además un comando `claude --resume` que elige el perfil donde
  está su transcript, o el motivo por el que no
  se puede reanudar: su transcript ya no está en disco, o la fila es una copia
  guardada.

Las consultas usan sintaxis FTS5: `AND`, `OR`, `NOT`, `"frase exacta"`,
`prefijo*`. Un término que FTS5 no puede parsear (`read-only`) se entrecomilla
solo y el resto de la consulta se conserva. `--source personal|work` filtra
los tres; `--project <substring>` filtra `search` y `recall`.

## Cómo funciona

```text
~/.claude/projects/**/*.jsonl ──┐
~/.claude-work/projects/...   ──┤   funes sync          ┌─► search / recall / refs
memory/*.md, checkpoints/*.md ──┼──► (timer, 6 h) ──► funes.db ──┼─► mem / usage / sql
~/.claude/decisions/**/*.md   ──┘   (SQLite, FTS5)      └─► backups verificados ──► funes restore
```

`sync` lee solo lo que cambió: un archivo que creció se lee desde donde paró el
último sync, después de comprobar que lo archivado sigue ahí. Qué hace cuando
cambia una fuente:

| El archivo fuente... | El archivo de funes... |
|---|---|
| creció | agrega las líneas nuevas |
| se borró (la limpieza de ~30 días) | conserva la sesión; search y recall la siguen encontrando |
| se truncó, reescribió o recreó | refleja el archivo como está ahora y guarda la versión archivada como `_quarantine/replaced/<id>` (`<id>~2`, `~3` para reescrituras posteriores; el aviso del sync la nombra), alcanzable con `recall --session` |
| se está escribiendo (media línea) | espera a que la línea termine |
| tiene una línea completa que no es JSON, o JSON cuyo `uuid`, `parentUuid`, `type`, `timestamp` o rol es un objeto o una lista | la guarda en `rejected_lines` y archiva el resto |
| es una nota curada que se editó o borró | agrega una versión, o un tombstone una vez leído el árbol entero |
| es otro archivo con el id de una sesión ya archivada en el mismo perfil | saltea el archivo nuevo con un error (el sync sale con 1) y deja los dos intactos; un archivo que se movió (la ruta vieja ya no está y sigue sus registros) se sigue |

`recall` lee texto indexado. Un registro guardado que no tiene (solo su JSON
crudo, o una línea rechazada) igual está:
`funes sql "SELECT seq, raw FROM messages WHERE session_id = '_quarantine/replaced/<id>' AND source = 'personal'"`
(y lo mismo sobre `rejected_lines`).

El límite: en un archivo de más de 64 KiB, una reescritura en el medio que
conserva el primer y el último registro y crece se toma como append.

Por qué búsqueda por palabras clave y no embeddings, con la medición:
[docs/retrieval.md](docs/retrieval.md) (en inglés).

## Privacidad

- Los transcripts tienen output de comandos y los archivos que leyó Claude. El
  archivo y sus backups se crean `0600`, en directorios creados `0700`. No los
  commitees, sincronices ni subas.
- Los dos perfiles (`personal` y `work`) van a un mismo archivo por defecto.
  `--source` es un filtro, no una frontera: quien puede leer el archivo lee los
  dos. Para archivos separados, corré uno por perfil con su propio `FUNES_DB` y
  `FUNES_SOURCES` (`FUNES_SOURCES=personal FUNES_DB=~/personal.db funes sync`,
  `FUNES_SOURCES=work FUNES_DB=~/work.db funes sync`): un perfil que queda afuera
  no se lee para nada, ni transcripts ni notas curadas. Los links se siguen tal
  como están en disco: un symlink dentro de un perfil que apunta al otro se lee
  como parte del perfil que lo contiene. Las notas de decisiones se leen de la
  carpeta de arriba de cada raíz de proyectos (`<perfil>/decisions/`), así que
  las raíces a medida necesitan una carpeta propia por perfil: si dos raíces
  comparten padre, su `decisions/` no se lee para ninguna (con un aviso).
- Las consultas abren el archivo en solo lectura y nunca lo crean.

## Uso de tokens

```bash
uv run funes usage --by month --subagents exclude
uv run funes usage --by project --since 2026-09-01 --limit 10
uv run funes usage --by model --json
```

Claude Code escribe una línea por bloque de contenido y repite el `usage` de la
respuesta en cada una, así que sumar líneas cuenta una respuesta unas dos
veces. funes cuenta cada respuesta de la API una vez. Columnas: llamadas,
output, cache read y write, input, hit rate, contexto promedio por llamada y la
proporción de llamadas con 400k o más de contexto. Son tokens, no facturación. Cómo se atribuyen las copias de sesiones
retomadas y subagentes: [docs/token-attribution.md](docs/token-attribution.md) (en inglés).

## Notas curadas

funes también versiona notas escritas a mano: `<project>/memory/*.md` (salvo
el índice `MEMORY.md`), `<project>/checkpoints/*.md` y `decisions/**/*.md` al
lado del `projects/` de cada perfil (`~/.claude/decisions`,
`~/.claude-work/decisions`). Cada cambio es
una fila nueva y un archivo borrado deja un tombstone, así su historia queda.

```bash
uv run funes mem "plans AND adrs" --kind decision --history
```

`funes schema` imprime las tablas y columnas; `funes sql "SELECT ..."` corre
una consulta de solo lectura.

## Instalación y operación

El CI corre los tests en Linux y macOS. El timer que instala `install.sh` es una
unit de systemd, así que necesita Linux; en macOS corré `funes sync` a mano o
desde tu propio scheduler. Windows no está soportado (usa `fcntl` y `os.pread`). Necesita [uv](https://docs.astral.sh/uv/) y no tiene
dependencias en runtime.

```bash
./install.sh --dry-run     # imprime los units que instalaría
./install.sh               # instala y arranca el timer de systemd del usuario
systemctl --user list-timers funes.timer
journalctl --user -u funes -f
```

El timer corre `funes sync` 2 minutos después del arranque (enseguida si
iniciás sesión más tarde) y 6 horas después de cada corrida. Es un timer **de
usuario**: el systemd del usuario suele arrancar al iniciar sesión y frenar al
cerrarla, así que una
máquina que quedó en la pantalla de login no archiva nada hasta que entrás
(`loginctl enable-linger` lo deja corriendo). El unit corre este checkout con
el `uv` que encontró al instalarlo. Las variables de abajo, y `XDG_DATA_HOME`,
se escriben en el unit si están definidas cuando corrés `install.sh`, porque el
systemd del usuario no ve el entorno de tu shell; las rutas tienen que ser
absolutas. Volvé a correrlo si movés el checkout o cambiás alguna, desde una
shell que tenga todas las variables que quieras conservar: el unit se reescribe
desde esa shell, e `install.sh` avisa por cada variable que el unit instalado
tiene y la shell no. `FUNES_SOURCES` es la excepción: se niega a reinstalar si
eso la sacara, porque pasaría a leer todos los perfiles; definí
`FUNES_SOURCES=personal,work` para ampliarla a propósito.

| Variable | Default |
|---|---|
| `FUNES_DB` | `$XDG_DATA_HOME/funes/funes.db` (`~/.local/share/funes/funes.db`) |
| `FUNES_SOURCES` | `personal,work`. Los perfiles que lee `sync`; uno que queda afuera no se lee para nada |
| `FUNES_PERSONAL_ROOT` | `~/.claude/projects` |
| `FUNES_WORK_ROOT` | `~/.claude-work/projects` (un segundo perfil; se saltea si no existe). Cualquiera de las dos, definida y ausente, da un aviso |
| `FUNES_BACKUP_DIR` | `~/backups/funes`. Si está definida se usa siempre, por delante de `FUNES_BACKUP_MOUNT` |
| `FUNES_BACKUP_MOUNT` | sin definir. El punto de montaje de un disco externo: los backups van a `<mount>/funes` mientras está montado, y a `~/backups/funes` con un aviso mientras no |
| `FUNES_BACKUP_KEEP` | `3` |

Una variable definida con valor vacío cuenta como no definida.

`funes` sin comando imprime la ayuda; `funes sync` archiva.

## Backups

Después de cada sync, funes se fija si alguna copia ya guarda el estado actual
del archivo: cada cambio sortea un token `state` nuevo en la misma transacción.
Si ninguna lo tiene, hace una, aunque ese sync no haya visto nada nuevo: un
backup que falló queda pendiente hasta que uno sale bien. Una copia es:

1. un snapshot (`VACUUM INTO`) del archivo, abierto en solo lectura, a un
   temporal privado al lado de las copias;
2. verificado: `integrity_check`, tablas, versión de esquema, id del archivo,
   una consulta de texto completo;
3. comprimido, con el gzip comprobado para que descomprima exactamente a los
   bytes verificados;
4. publicado con su nombre final (`funes-<db_id>-<stamp>-g<generation>.db.gz`)
   y un manifiesto (`.ok`: estado, tamaño, sha256, sha256 del snapshot). Una
   copia sin manifiesto válido no cuenta;
5. rotado: quedan la copia nueva y las `FUNES_BACKUP_KEEP - 1` más recientes
   del mismo archivo.

Si falla un paso hasta la publicación, las copias anteriores quedan intactas y
el comando sale con código 1. La rotación es best effort: una copia que no
puede borrar se loguea y queda. `funes backup` hace una ahora.

El manifiesto solo prueba que la copia estaba bien cuando se hizo: un byte que
se da vuelta después en el disco deja el tamaño, y con él la copia, válidos. Por
eso `funes sync` además vuelve a hashear cada copia una vez por día, antes de
decidir si hay un backup pendiente, y `funes backup --verify-existing` las
hashea todas ahora. Una copia que ya no coincide con su manifiesto (otros bytes, un archivo
truncado, un manifiesto que nombra otra generación o no se puede leer) se aparta,
nunca se borra: su manifiesto pasa a `.ok.bad`, deja de contar y la rotación no
la toca; si ninguna otra copia tiene el estado actual del archivo, el mismo sync
hace una nueva. La corrida sale con código 1, igual que cuando una copia no se
puede leer: un error de lectura no aparta nada y la copia se vuelve a revisar en
el próximo sync. La rotación solo borra copias con una revisión buena
registrada, así que una copia que no se pudo revisar queda. Cada copia se
revisa en el primer sync que llega al menos 24 horas después de su última
revisión, así que un daño puede pasar sin notarse un día o más, según cuándo
corran los syncs. La rotación confía en esa última revisión y no vuelve a
hashear una copia antes de borrar una más vieja; la rotación nunca borra la copia
recién publicada, que se hasheó entera momentos antes; un daño posterior a ese
hash sigue siendo posible.
`funes stats` muestra la edad de la última copia, si hay cambios
pendientes, cuándo se revisaron por última vez los bytes de cada copia y las
copias apartadas; esas las borrás vos después de mirarlas.

### Restaurar

`funes restore` nunca toca el archivo vivo. Restaura a un directorio nuevo y
el cambio lo hacés a mano. Sabe cuál es el archivo vivo por el `FUNES_DB` (o el
`XDG_DATA_HOME`) de tu shell: si tu unit define alguno (`systemctl --user cat
funes.service`), definí el mismo en la shell antes.

```bash
systemctl --user stop funes.timer funes.service                 # 1. nada escribe mientras tanto
uv run funes restore ~/backups/funes/funes-<db_id>-<stamp>-g<n>.db.gz ~/funes-restore
FUNES_DB=~/funes-restore/funes.db uv run funes stats             # 2. validar la copia
FUNES_DB=~/funes-restore/funes.db uv run funes recall "<algo que sepas que está>"
```

`restore` exige el manifiesto `.ok` con tamaño y sha256 que coincidan.
Descomprime a un temporal privado, le corre los chequeos del backup, exige el
estado del manifiesto y comprueba que el archivo sea exactamente el snapshot
que el backup verificó; recién ahí publica `<dir>/funes.db` (`0600`). No
escribe nada si `<dir>` ya tiene un `funes.db` o un sidecar (`-wal`, `-shm`,
`-journal`), o si `<dir>/funes.db` es la ruta del archivo vivo, aunque esté
movido.

3. Mové el `funes.db` viejo a un costado **junto con** su `-wal` y `-shm`: el
   `-wal` puede tener cambios que el `.db` solo no tiene. No los borres todavía.
4. Mové la copia a la ruta que usa el timer (el `FUNES_DB` de su unit, si no el
   default de arriba), validala ahí con `FUNES_DB=<esa ruta> uv run funes
   stats` y recién después `systemctl --user start funes.timer`. Guardá los
   viejos: un sync no puede recuperar lo que se archivó después del sello de la
   copia a partir de transcripts que ya no están, y esos registros solo viven
   en el archivo viejo. Compará los dos (`funes stats`, un `recall` de algo
   reciente) y borrá los viejos recién cuando no falte nada que necesites, o
   aceptes perderlo.

## Desarrollo

```bash
uv run pytest -q
uvx ruff check --select I,F src tests eval
uv run python eval/run.py   # eval de recuperación sobre un corpus sintético
```

Un cambio de ranking cambia `eval/results.json`: regeneralo con
`uv run python eval/run.py --json > eval/results.json` y commitealo junto con el
cambio ([eval/README.md](eval/README.md), en inglés). El CI corre los tests, ruff y la demo, en Python 3.12 y en la última versión estable.

## Licencia

MIT, ver [LICENSE](LICENSE).
