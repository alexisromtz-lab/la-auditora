#!/usr/bin/env python3
"""Publicacion determinista en dev.to: el cuerpo viaja como body_markdown.

Copiar de una pagina renderizada destruye el markdown -- `##`, `|`, vallas y
`---` son markup y no viajan en el portapapeles; lo que llega es el texto
visible, y `## 3.` degrada a lista ordenada. Este instrumento manda la
proyeccion `devto.md` tal cual en una peticion HTTP, asi que no hay viaje que
pueda perder estructura.

Por defecto **no envia nada**: imprime el payload, su tamano y la huella del
cuerpo. `--enviar` es el unico camino que escribe en la red, y exige la clave
en el entorno (`DEVTO_API_KEY`) o en un archivo. La clave nunca se imprime: se
publica nombre, longitud y prefijo de 4 caracteres.

Uso:
    python3 tools/publicar_devto.py --raiz .                      # seco, todo
    python3 tools/publicar_devto.py --raiz . --slug <slug> --enviar
    python3 tools/publicar_devto.py --reparar <slug> --enviar     # PUT idempotente
    python3 tools/publicar_devto.py --archivo x.md --borrador --enviar
    python3 tools/publicar_devto.py --listar                      # id | titulo
    python3 tools/publicar_devto.py --pre-vuelo                   # esta maquina, ?puede publicar?
    python3 tools/publicar_devto.py --canonicos --raiz .          # ?a donde apunta cada post?

RC: 0 sin cambio o publicado · 1 desfase en --check · 2 configuracion
(clave ausente, proyeccion ilegible) · 3 error de la API · 4 limite de la API
(429) · 5 cifras que cambian en una sustitucion · 6 canonica invalida ·
7 el cuerpo no esta en ingles · 8 la red no alcanza dev.to · 9 falta una
proyeccion · 10 al menos una canonica incoherente · 11 el PUT borraria un pie
que la fuente no tiene (medido: 6 de 42 articulos vivos), o el articulo que
`--archivo` iba a crear ya vive en la cuenta · 20 argumentos.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from devto import NOMBRE  # noqa: E402
from equivalencia_en import UMBRAL_ES_ABSOLUTO, densidad_es  # noqa: E402
from paginas_articulos import SITIO, SITIO_EN, cosechar  # noqa: E402

API = "https://dev.to/api"
VARIABLES = ("DEVTO_API_KEY", "DEV_TO_API_KEY")
MAX_TAGS = 4
AGENTE = "platino-labs-publicar-devto/1 (+https://github.com/alexisromtz-lab/la-auditora)"


class Config(Exception):
    """Falta la clave o la proyeccion no es legible."""


def _del_archivo(ruta: Path, variables) -> tuple[str, str] | None:
    """Ultima aparicion de cualquiera de los nombres en un `.env`.

    Un `.env` no es un archivo de una sola clave: se busca el nombre y se
    devuelve solo su valor. Nada del resto del archivo sale de aqui.
    """
    encontrado = None
    for linea in ruta.read_text(encoding="utf-8", errors="replace").splitlines():
        limpia = linea.strip()
        if not limpia or limpia.startswith("#") or "=" not in limpia:
            continue
        nombre, valor = limpia.split("=", 1)
        nombre = nombre.strip().removeprefix("export ").strip()
        if nombre in variables:
            valor = valor.strip().strip('"').strip("'").strip()
            if valor:
                encontrado = (valor, "%s:%s" % (ruta, nombre))
    if encontrado:
        return encontrado
    # Un archivo que solo contiene la clave, sin `=`. Se exige que no haya
    # ninguna asignacion: un `.env` con otras claves no es un archivo de clave.
    lineas = [
        linea.strip()
        for linea in ruta.read_text(encoding="utf-8", errors="replace").splitlines()
        if linea.strip() and not linea.strip().startswith("#")
    ]
    if len(lineas) == 1 and "=" not in lineas[0]:
        unico = lineas[0].strip('"').strip("'").strip()
        if unico:
            return unico, str(ruta)
    return None


def clave(archivo: str | None = None, variables=VARIABLES) -> tuple[str, str]:
    """La clave y su origen. El valor no sale de aqui."""
    if archivo:
        ruta = Path(archivo).expanduser()
        if not ruta.exists():
            raise Config("no existe el archivo de clave: %s" % archivo)
        hallada = _del_archivo(ruta, variables)
        if not hallada:
            raise Config("en %s no hay ninguna de estas claves: %s" % (ruta, ", ".join(variables)))
        return hallada
    for nombre in variables:
        valor = os.environ.get(nombre, "").strip()
        if valor:
            return valor, nombre
    raise Config(
        "clave ausente (%s). Generala en dev.to/settings/extensions y exportala:\n"
        "  export %s=...   # nunca en el chat, nunca en un commit\n"
        "  o pásala con --clave-archivo <ruta al .env>"
        % (" / ".join(variables), variables[0])
    )


def describir_clave(valor: str) -> str:
    return "len=%d prefijo=%s..." % (len(valor), valor[:4])


def separar(texto: str) -> tuple[dict, str]:
    """Encabezado y cuerpo de una proyeccion devto.md."""
    if not texto.startswith("---\n"):
        raise Config("la proyeccion no abre con '---': no es front matter")
    partes = texto.split("\n---\n", 1)
    if len(partes) != 2:
        raise Config("la proyeccion no cierra el front matter")
    cabecera, cuerpo = partes
    encabezado = {}
    for linea in cabecera.lstrip("-\n").split("\n"):
        if not linea.strip():
            continue
        if ": " not in linea:
            raise Config("linea de encabezado ilegible: %r" % linea)
        nombre, valor = linea.split(": ", 1)
        if len(valor) >= 2 and valor[0] == '"' and valor[-1] == '"':
            valor = valor[1:-1].replace('\\\\', '\\').replace('\\"', '"')
        encabezado[nombre] = valor
    return encabezado, cuerpo


TAG_LEGAL = re.compile(r"^[a-z0-9]+$")


def payload(encabezado: dict, cuerpo: str, publicado: bool) -> dict:
    """El cuerpo viaja intacto: es el unico campo que no se puede reconstruir."""
    tags = [t.strip() for t in encabezado.get("tags", "").split(",") if t.strip()]
    ilegales = [t for t in tags if not TAG_LEGAL.match(t)]
    if ilegales:
        # dev.to corta la publicacion entera con 422 por un solo guion en un tag.
        raise Config(
            "tags ilegales para dev.to (solo minusculas y numeros): %s\n"
            "  corre tools/devto.py --raiz . --aplicar para regenerar la proyeccion"
            % ", ".join(ilegales)
        )
    datos = {
        "article": {
            "title": encabezado["title"],
            "published": publicado,
            "body_markdown": cuerpo,
            "description": encabezado.get("description", ""),
            "canonical_url": encabezado.get("canonical_url", ""),
            "tags": tags[:MAX_TAGS],
        }
    }
    # `series` solo viaja si el encabezado la declara: un campo vacio no es lo
    # mismo que un articulo sin serie, y dev.to lo guarda como serie "".
    if encabezado.get("series"):
        datos["article"]["series"] = encabezado["series"]
    return datos


def huella(cuerpo: str) -> str:
    return hashlib.sha256(cuerpo.encode("utf-8")).hexdigest()[:12]


VALLA = re.compile(r"^```[A-Za-z0-9_+-]*\s*$")


def normalizar(cuerpo: str) -> str:
    """El cuerpo comparable: sin lo que dev.to reescribe al guardar.

    Medido contra el articulo vivo, dev.to hace dos cosas que no hacemos
    nosotros: quita la linea en blanco inicial y etiqueta las vallas
    desnudas (``` -> ```shell / ```python). Comparar byte a byte hacia que
    la reparacion "idempotente" enviara un PUT en cada corrida. Se compara
    todo lo demas, incluida la estructura: una valla ausente sigue siendo
    un desfase.
    """
    lineas = cuerpo.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lineas = ["```" if VALLA.match(l.rstrip()) else l.rstrip() for l in lineas]
    while lineas and not lineas[0]:
        lineas.pop(0)
    while lineas and not lineas[-1]:
        lineas.pop()
    return "\n".join(lineas)


def transporte_urllib(metodo: str, url: str, clave_api: str, datos: dict | None):
    cuerpo = json.dumps(datos, ensure_ascii=False).encode("utf-8") if datos is not None else None
    peticion = urllib.request.Request(url, data=cuerpo, method=metodo)
    peticion.add_header("api-key", clave_api)
    peticion.add_header("Content-Type", "application/json")
    peticion.add_header("Accept", "application/json")
    # dev.to responde 403 al User-Agent por defecto de urllib: un cliente que no
    # se identifica no pasa el filtro. Medido, no supuesto.
    peticion.add_header("User-Agent", AGENTE)
    try:
        with urllib.request.urlopen(peticion, timeout=30) as respuesta:
            return respuesta.status, json.loads(respuesta.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as error:
        crudo = error.read().decode("utf-8", "replace")
        try:
            return error.code, json.loads(crudo)
        except ValueError:
            return error.code, {"error": crudo[:400]}


def _exigir_encabezado(encabezado: dict, ruta: Path) -> None:
    for obligatoria in ("title", "canonical_url"):
        if not encabezado.get(obligatoria):
            raise Config("%s: falta %s en el encabezado" % (ruta, obligatoria))


def leer(raiz: Path, slug: str) -> tuple[dict, str, Path]:
    ruta = raiz / "portafolio" / "articulos" / slug / NOMBRE
    if not ruta.exists():
        raise Config("no existe la proyeccion: %s (corre tools/devto.py --raiz .)" % ruta)
    encabezado, cuerpo = separar(ruta.read_text(encoding="utf-8"))
    _exigir_encabezado(encabezado, ruta)
    return encabezado, cuerpo, ruta


def leer_ruta(ruta: Path) -> tuple[dict, str, Path]:
    """Un .md ya escrito en el dialecto de dev.to, fuera del portafolio."""
    if not ruta.exists():
        raise Config("no existe el archivo: %s" % ruta)
    encabezado, cuerpo = separar(ruta.read_text(encoding="utf-8"))
    _exigir_encabezado(encabezado, ruta)
    return encabezado, cuerpo, ruta


def slugs_en(raiz: Path) -> list[str]:
    metas, errores = cosechar(raiz)
    for e in errores:
        print("ENCABEZADO ILEGIBLE: %s" % e, file=sys.stderr)
    if errores:
        raise Config("hay articulos con encabezado ilegible")
    return [m["slug"] for m in metas if m["lang"] == "en"]


def publicar(
    raiz: Path,
    slug: str,
    clave_api: str,
    transporte,
    publicado: bool,
    enviar: bool,
    permitir_es: bool = False,
) -> int:
    encabezado, cuerpo, ruta = leer(raiz, slug)
    datos = payload(encabezado, cuerpo, publicado)
    print("%-56s %s" % (slug, ruta.name))
    print(
        "  titulo=%r\n  cuerpo=%d lineas %d B sha256:%s\n  canonical=%s\n  tags=%s\n  published=%s"
        % (
            encabezado["title"],
            cuerpo.count("\n") + 1,
            len(cuerpo.encode("utf-8")),
            huella(cuerpo),
            encabezado["canonical_url"],
            ", ".join(datos["article"]["tags"]),
            publicado,
        )
    )
    densidad = densidad_es(cuerpo)
    if densidad > UMBRAL_ES_ABSOLUTO:
        print(
            "  IDIOMA: %.1f marcas espanolas por 1000 caracteres (umbral %.1f): este cuerpo no esta en ingles"
            % (densidad, UMBRAL_ES_ABSOLUTO)
        )
        if enviar and not permitir_es:
            print(
                "  RECHAZADO: lo que se publica viaja en ingles. Traduce el cuerpo en su propio articulo;"
                " --permitir-es solo si de verdad quieres publicar en espanol.",
                file=sys.stderr,
            )
            return 7
    if not enviar:
        print("  SECO: no se envio nada. --enviar para publicar.")
        return 0
    estado, respuesta = transporte("POST", API + "/articles", clave_api, datos)
    if estado not in (200, 201):
        return fallo_de_api(estado, respuesta)
    print("  PUBLICADO id=%s url=%s" % (respuesta.get("id"), respuesta.get("url")))
    return 0


def publicar_archivo(
    ruta: Path,
    clave_api: str,
    transporte,
    publicado: bool,
    enviar: bool,
    permitir_es: bool = False,
) -> int:
    """Crea un articulo desde un .md que ya habla el dialecto de dev.to.

    No hay `devto.md` que proyectar ni slug del portafolio: el archivo vive en
    otro repositorio y su unica forma de viajar es tal cual. Por eso la
    visibilidad se declara en la linea de ordenes y **no** se lee del
    encabezado: `published: false` escrito en el archivo es la intencion de
    quien lo redacto, no el estado del articulo, y derivar la visibilidad del
    papel es el defecto que publico un borrador sin que nadie lo pidiera
    (medido el 12-Nov-2026).

    Antes de crear se lista la cuenta y se busca el mismo articulo: un POST a
    ciegas sobre uno que ya existe publica dos veces, y dev.to no tiene DELETE
    (medido: 404 en la API v1), asi que el duplicado no se deshace.
    """
    encabezado, cuerpo, ruta = leer_ruta(ruta)
    datos = payload(encabezado, cuerpo, publicado)
    print("%s" % ruta)
    print(
        "  titulo=%r\n  cuerpo=%d lineas %d B sha256:%s\n  canonical=%s\n  tags=%s\n  published=%s"
        % (
            encabezado["title"],
            cuerpo.count("\n") + 1,
            len(cuerpo.encode("utf-8")),
            huella(cuerpo),
            encabezado["canonical_url"],
            ", ".join(datos["article"]["tags"]),
            publicado,
        )
    )
    declarado = encabezado.get("published")
    if declarado is not None:
        print("  el archivo declara published: %s; la visibilidad la decide la bandera" % declarado)
    if datos["article"].get("series"):
        print("  series=%r" % datos["article"]["series"])
    densidad = densidad_es(cuerpo)
    if densidad > UMBRAL_ES_ABSOLUTO:
        print(
            "  IDIOMA: %.1f marcas espanolas por 1000 caracteres (umbral %.1f): este cuerpo no esta en ingles"
            % (densidad, UMBRAL_ES_ABSOLUTO)
        )
        if enviar and not permitir_es:
            print(
                "  RECHAZADO: lo que se publica viaja en ingles. Traduce el cuerpo en su propio articulo;"
                " --permitir-es solo si de verdad quieres publicar en espanol.",
                file=sys.stderr,
            )
            return 7
    if not enviar:
        print("  SECO: no se envio nada. --enviar para publicar.")
        return 0
    estado, listado = transporte("GET", API + "/articles/me/all?per_page=1000", clave_api, None)
    if estado != 200:
        print("API %d al listar: %s" % (estado, json.dumps(listado)[:400]), file=sys.stderr)
        return 3
    remoto, por = localizar(listado, encabezado, "")
    if remoto is not None:
        sys.stdout.flush()
        print(
            "  FRENO: ya vive un articulo reconocido por %s (id=%s published=%s): %s"
            % (por, remoto.get("id"), bool(remoto.get("published")), remoto.get("url")),
            file=sys.stderr,
        )
        print(
            "  Un POST lo duplicaria y dev.to no tiene DELETE. Para cambiar el que ya vive alla: --reparar <slug>.",
            file=sys.stderr,
        )
        return 11
    estado, respuesta = transporte("POST", API + "/articles", clave_api, datos)
    if estado not in (200, 201):
        return fallo_de_api(estado, respuesta)
    print("  PUBLICADO id=%s url=%s" % (respuesta.get("id"), respuesta.get("url")))
    return 0


def localizar(listado, encabezado: dict, slug: str):
    """El articulo remoto y la clave por la que se reconocio.

    El articulo publicado a mano en el editor web no tiene `canonical_url`, asi
    que buscar solo por canonica lo declara inexistente. Se degrada a titulo,
    nunca a «el primero que haya».
    """
    canonica = encabezado["canonical_url"]
    for a in listado:
        if a.get("canonical_url") == canonica:
            return a, "canonical_url"
    if slug.isdigit():
        for a in listado:
            if str(a.get("id")) == slug:
                return a, "id"
    titulo = (encabezado.get("title") or "").strip()
    if titulo:
        for a in listado:
            if (a.get("title") or "").strip() == titulo:
                return a, "title"
    return None, ""


SEGUNDOS = re.compile(r"try again in (\d+) seconds?")


def fallo_de_api(estado: int, respuesta) -> int:
    """El RC de una respuesta que no es 200/201. 429 no es lo mismo que un 422.

    dev.to limita la creacion de articulos: el 429 es una condicion del
    transporte y llega con los segundos que hay que esperar. Tratarlo como un
    fallo del payload invita a reescribirlo, que es justo lo que no hay que
    hacer. No se reintenta solo: un POST reintentado a ciegas puede publicar dos
    veces.
    """
    texto = json.dumps(respuesta)[:400]
    if estado == 429:
        espera = SEGUNDOS.search(json.dumps(respuesta))
        print(
            "  LIMITE DE LA API (429): %s\n"
            "  No se reintenta solo: un POST repetido a ciegas publica dos veces. "
            "Espera %s s y vuelve a correr el mismo comando."
            % (texto, espera.group(1) if espera else "unos 30"),
            file=sys.stderr,
        )
        return 4
    print("  API %d: %s" % (estado, texto), file=sys.stderr)
    return 3


PIE = re.compile(r"<!--\s*HUELLA-PIE-[A-Za-z0-9-]+")


def pies_huerfanos(remoto: str, local: str) -> list[str]:
    """Los pies que el articulo vivo lleva y la fuente no.

    Se editaron en el editor de dev.to y nunca volvieron al arbol. Un PUT
    manda el cuerpo local entero, asi que los borra en silencio: el articulo
    pierde el enlace saliente a la canonica. Medido el 12-Nov-2026: 6 de los
    42 articulos vivos llevan un pie que no existe en ningun repo.
    """
    return sorted({m.group(0) for m in PIE.finditer(remoto) if m.group(0) not in local})


def reparar(raiz: Path, slug: str, clave_api: str, transporte, publicado, enviar: bool, forzar: bool = False) -> int:
    """PUT idempotente: si el cuerpo remoto ya es el local, no se envia nada.

    `publicado=None` significa "no tocar la visibilidad". Antes, el valor salia
    siempre de la linea de ordenes y nunca del articulo que ya vivia alla: un
    `--reparar` sobre un borrador mandaba `published: True` y lo publicaba. Un
    borrador salio a la luz sin que nadie lo pidiera.
    """
    encabezado, cuerpo, _ = leer(raiz, slug)
    estado, listado = transporte("GET", API + "/articles/me/all?per_page=1000", clave_api, None)
    if estado != 200:
        print("API %d al listar: %s" % (estado, json.dumps(listado)[:400]), file=sys.stderr)
        return 3
    canonica = encabezado["canonical_url"]
    remoto, por = localizar(listado, encabezado, slug)
    if remoto is None:
        print("%s: no hay articulo en dev.to con canonical_url ni con titulo %s" % (slug, canonica), file=sys.stderr)
        return 3
    print("%s: reconocido por %s (id=%s)" % (slug, por, remoto.get("id")))
    if not remoto.get("canonical_url"):
        print("  WARN: el articulo remoto no declara canonica; el PUT la añade (%s)" % canonica)
    remoto_publicado = bool(remoto.get("published"))
    visibilidad = remoto_publicado if publicado is None else bool(publicado)
    mismo_cuerpo = normalizar(remoto.get("body_markdown") or "") == normalizar(cuerpo)
    if mismo_cuerpo and visibilidad == remoto_publicado:
        print("%s: sin cambio (id=%s, sha256:%s)" % (slug, remoto["id"], huella(cuerpo)))
        return 0
    if mismo_cuerpo:
        print("%s: cuerpo identico (id=%s, sha256:%s)" % (slug, remoto["id"], huella(cuerpo)))
    else:
        huerfanos = pies_huerfanos(remoto.get("body_markdown") or "", cuerpo)
        if huerfanos:
            sys.stdout.flush()
            print(
                "  FRENO: el remoto lleva %d pie(s) que la fuente no tiene: %s" % (len(huerfanos), ", ".join(huerfanos)),
                file=sys.stderr,
            )
            print(
                "  El PUT los borraria del articulo vivo: lleva el pie a la fuente, o declara --forzar para descartarlo.",
                file=sys.stderr,
            )
            if enviar and not forzar:
                return 11
        print(
            "%s: DESFASE id=%s remoto=%d B local=%d B sha256:%s"
            % (slug, remoto["id"], len(remoto.get("body_markdown") or ""), len(cuerpo.encode("utf-8")), huella(cuerpo))
        )
    if visibilidad == remoto_publicado:
        print("  visibilidad: %s, no se toca" % ("publicado" if remoto_publicado else "borrador"))
    else:
        print(
            "  visibilidad: %s -> %s (declarada en la linea de ordenes)"
            % ("publicado" if remoto_publicado else "borrador", "publicado" if visibilidad else "borrador")
        )
    if not enviar:
        print("  SECO: no se envio nada. --enviar para reparar.")
        return 0
    datos = payload(encabezado, cuerpo, visibilidad)
    estado, respuesta = transporte("PUT", "%s/articles/%s" % (API, remoto["id"]), clave_api, datos)
    if estado not in (200, 201):
        return fallo_de_api(estado, respuesta)
    print("  REPARADO id=%s url=%s" % (respuesta.get("id"), respuesta.get("url")))
    return 0


NUMERO = re.compile(r"\d+(?:[.,\s]\d+)*\s*%?")
MILES = re.compile(r"[.,](?=\d{3}$)")


def _canonico(hallado: str) -> str:
    """Una cifra sin su formato: '1 015' y '1,015' son el mismo numero."""
    limpio = hallado.replace(" ", "")
    limpio = MILES.sub("", limpio)
    return limpio.replace(",", ".")


def numeros(texto: str) -> dict:
    """El multiconjunto de cifras de un cuerpo. Una traduccion no puede cambiarlo."""
    cuenta: dict = {}
    for hallado in NUMERO.findall(texto):
        clave = _canonico(hallado)
        cuenta[clave] = cuenta.get(clave, 0) + 1
    return cuenta


def sustituir(
    identificador: str,
    cuerpo_nuevo: Path,
    clave_api: str,
    transporte,
    enviar: bool,
    titulo: str | None = None,
    excusa: str | None = None,
    canonica: str | None = None,
) -> int:
    """Reemplaza el cuerpo de un articulo vivo. Rechaza una traduccion que mueva una cifra.

    Con --canonica y sin --cuerpo solo re-apunta la canonica: el cuerpo viaja
    intacto. Sirve para que un articulo en espanol declare como canonico a su
    gemelo en ingles en vez de a si mismo, que es lo que hoy los hace competir.
    """
    if cuerpo_nuevo is None and canonica is None:
        raise ValueError("--sustituir necesita --cuerpo o --canonica")
    if canonica is not None and not canonica.startswith("https://"):
        print("--canonica exige una URL https (recibido: %s)" % canonica, file=sys.stderr)
        return 2
    estado, listado = transporte("GET", API + "/articles/me/all?per_page=1000", clave_api, None)
    if estado != 200:
        print("API %d al listar: %s" % (estado, json.dumps(listado)[:400]), file=sys.stderr)
        return 3
    remoto = next((a for a in listado if str(a.get("id")) == str(identificador)), None)
    if remoto is None:
        print("no hay articulo con id %s" % identificador, file=sys.stderr)
        return 3
    viejo = remoto.get("body_markdown") or ""
    nuevo = cuerpo_nuevo.read_text(encoding="utf-8") if cuerpo_nuevo else viejo
    actual = remoto.get("canonical_url") or ""
    if canonica is not None and canonica == remoto.get("url"):
        print("  NO SE ENVIA: la canonica es la URL del propio articulo (%s)" % canonica, file=sys.stderr)
        print("  Una canonica a si mismo no deduplica nada: apunta al gemelo o al sitio.", file=sys.stderr)
        return 6
    print("id=%s titulo remoto: %s" % (remoto["id"], remoto.get("title")))
    print("  cuerpo remoto %d B -> nuevo %d B" % (len(viejo.encode("utf-8")), len(nuevo.encode("utf-8"))))
    if canonica is not None:
        print("  canonica %s -> %s" % (actual or "(ninguna)", canonica))
    if normalizar(viejo) == normalizar(nuevo) and (canonica is None or canonica == actual):
        print("  sin cambio (sha256:%s)" % huella(nuevo))
        return 0
    antes, despues = numeros(viejo), numeros(nuevo)
    if antes != despues and not excusa:
        solo_viejo = {k: v for k, v in antes.items() if despues.get(k) != v}
        solo_nuevo = {k: v for k, v in despues.items() if antes.get(k) != v}
        print("  NO SE ENVIA: las cifras no coinciden.", file=sys.stderr)
        print("    solo en el remoto: %s" % solo_viejo, file=sys.stderr)
        print("    solo en el nuevo:   %s" % solo_nuevo, file=sys.stderr)
        print("  Si el cambio de cifra es el proposito, dilo: --excusa \"<razon>\"", file=sys.stderr)
        return 5
    if excusa:
        print("  EXCUSA declarada: %s" % excusa)
    datos: dict = {"body_markdown": nuevo}
    if titulo:
        datos["title"] = titulo
    if canonica is not None:
        datos["canonical_url"] = canonica
    if not enviar:
        print("  SECO: no se envio nada. --enviar para sustituir.")
        return 0
    estado, respuesta = transporte("PUT", "%s/articles/%s" % (API, remoto["id"]), clave_api, {"article": datos})
    if estado not in (200, 201):
        return fallo_de_api(estado, respuesta)
    print("  SUSTITUIDO id=%s url=%s" % (respuesta.get("id"), respuesta.get("url")))
    guardado = respuesta.get("body_markdown") or ""
    print(
        "  guardado %d B | vallas=%d | h2=%d | vinetas=%d"
        % (
            len(guardado.encode("utf-8")),
            guardado.count("```") // 2,
            len(re.findall(r"^## ", guardado, re.M)),
            len(re.findall(r"^[-*] ", guardado, re.M)),
        )
    )
    return 0


def listar(clave_api: str, transporte) -> int:
    estado, listado = transporte("GET", API + "/articles/me/all?per_page=1000", clave_api, None)
    if estado != 200:
        print("API %d al listar: %s" % (estado, json.dumps(listado)[:400]), file=sys.stderr)
        return 3
    for a in sorted(listado, key=lambda x: x.get("published_at") or "", reverse=True):
        print("%-9s %s  %s" % (a.get("id"), (a.get("published_at") or "borrador")[:10], a.get("title", "")[:64]))
    print("\n%d articulo(s)." % len(listado))
    return 0


def idioma_de(post) -> str:
    """El idioma de un post ya publicado.

    dev.to devuelve `language` vacio en los articulos antiguos, asi que el
    idioma se mide sobre el cuerpo con el mismo detector y el mismo umbral que
    usa el pre-vuelo. Dos definiciones de "esta en ingles" se contradirian.
    """
    cuerpo = post.get("body_markdown") or ""
    texto = cuerpo + "\n" + (post.get("title") or "")
    return "es" if densidad_es(texto) > UMBRAL_ES_ABSOLUTO else "en"


def pagina_del_sitio(raiz: Path, canonica: str):
    """La pagina local que una canonica del sitio declara: (ruta, idioma).

    Devuelve (None, None) si la canonica no es de nuestro sitio: una canonica
    externa no se juzga, porque no hay nada en el arbol con que compararla.
    """
    if not canonica.startswith(SITIO):
        return None, None
    resto = canonica[len(SITIO):]
    if resto.startswith("en/"):
        idioma, resto = "en", resto[3:]
    else:
        idioma = "es"
    slug = resto.split("/")[0]
    if not slug:
        return None, None
    base = raiz / "portafolio" / "articulos"
    return base / ("en/" + slug if idioma == "en" else slug) / "index.html", idioma


def canonicos(raiz: Path, clave_api: str, transporte) -> int:
    """?A donde apunta la canonica de cada post vivo, y es coherente?

    Un canónico no se sostiene por declararse: se sostiene porque la pagina que
    declara existe y habla el mismo idioma. Tres fallas se miden aqui, y las
    tres son exactas -- no hay parecido ni umbral que decida:

      SIN_CANONICA   el post no declara canonica alguna
      MUERTA         la canonica apunta a una pagina que no esta en el arbol
      CRUZADA        la canonica es de otro idioma que el cuerpo del post

    Una canonica a si mismo (`PROPIA`) es lo que dev.to hace por defecto y no
    es un defecto: solo cuando hay otra copia del mismo idioma compite.
    """
    estado, listado = transporte("GET", API + "/articles/me/published?per_page=1000", clave_api, None)
    if estado != 200:
        print("API %d al listar: %s" % (estado, json.dumps(listado)[:400]), file=sys.stderr)
        return fallo_de_api(estado, listado)
    if not listado:
        print("NO_MEDIDO: dev.to no devolvio ningun articulo publicado")
        return 1
    idiomas = {a.get("id"): idioma_de(a) for a in listado}
    por_url = {a.get("url"): a for a in listado if a.get("url")}
    fallas = 0
    for a in sorted(listado, key=lambda x: x.get("id") or 0, reverse=True):
        idioma = idiomas.get(a.get("id"))
        canonica = (a.get("canonical_url") or "").strip()
        etiqueta = "%s  %s  %s" % (a.get("id"), idioma, canonica or "(ninguna)")
        if not canonica:
            print("SIN_CANONICA  " + etiqueta)
            fallas += 1
            continue
        if canonica == (a.get("url") or "").strip():
            # Se mide antes del gemelo: el gemelo de un post es el mismo, asi que
            # buscarlo primero etiquetaba de GEMELO lo que solo es el defecto por
            # defecto de dev.to, y dejaba PROPIA inalcanzable.
            print("PROPIA        " + etiqueta)
            continue
        ruta, idioma_pagina = pagina_del_sitio(raiz, canonica)
        if ruta is not None:
            if not ruta.is_file():
                print("MUERTA        %s\n                no existe %s" % (etiqueta, ruta.relative_to(raiz)))
                fallas += 1
            elif idioma_pagina != idioma:
                print("CRUZADA       %s\n                la pagina es %s y el post es %s" % (etiqueta, idioma_pagina, idioma))
                fallas += 1
            else:
                print("SITIO         " + etiqueta)
            continue
        gemelo = por_url.get(canonica)
        if gemelo is not None:
            if idiomas.get(gemelo.get("id")) != idioma:
                print(
                    "CRUZADA       %s\n                apunta al post %s, que esta en %s"
                    % (etiqueta, gemelo.get("id"), idiomas.get(gemelo.get("id")))
                )
                fallas += 1
            else:
                print("GEMELO        " + etiqueta)
            continue
        print(("PROPIA        " if canonica == a.get("url") else "EXTERNA       ") + etiqueta)
    print("\n%d articulo(s) publicado(s), %d canonica(s) incoherente(s)." % (len(listado), fallas))
    return 10 if fallas else 0


PROCEDIMIENTO = """
PROCEDIMIENTO DE PUBLICACION (lo que se publica viaja en ingles; las ordenes, en espanol)

  1. Traduce el cuerpo EN SU PROPIO articulo. Nunca publiques un duplicado: una
     URL por articulo, o dos cuerpos compiten entre si.
  2. Regenera las proyecciones desde el markdown:
       python3 tools/devto.py --raiz .
  3. Mira el payload sin abrir la red (imprime tamano y sha256):
       python3 tools/publicar_devto.py --raiz . --slug <slug>
  4. Envia:
       python3 tools/publicar_devto.py --raiz . --slug <slug> --enviar
  5. Lee de vuelta y anota el id y la url:
       python3 tools/publicar_devto.py --listar
  6. Si el articulo ya tiene pagina en el sitio, declara esa canonica:
       python3 tools/publicar_devto.py --sustituir <id> --canonica <url https>
     La canonica va a la pagina DEL IDIOMA DEL POST. Un post en espanol que
     apunta a una pagina en ingles no deduplica: le dice a Google que es una
     copia de otro idioma.
  7. Comprueba que el grafo de canonicas sigue entero:
       python3 tools/publicar_devto.py --canonicos --raiz .
     RC 10 nombra el post culpable. Una canonica a una pagina que no existe o
     de otro idioma se paga con el trafico de ese articulo, no con un error.

La clave se lee de DEVTO_API_KEY o de --clave-archivo <ruta>; su valor nunca se
imprime. Cada operario puede usar su propia cuenta y su propio archivo:
--clave-archivo ~/mi-clave.env. Un 429 no se reintenta a ciegas: publicaria dos
veces.
"""


def pre_vuelo(raiz: Path, slugs, valor: str, transporte, red: bool) -> int:
    """?Puede esta maquina publicar? Se responde antes de intentarlo, no despues.

    No abre ninguna conexion salvo con `--red`, y con `--red` la unica peticion
    es una lectura: comprobar que la clave autentica no publica nada.
    """
    print("PRE-VUELO de publicacion")
    peor = 0
    for slug in slugs:
        ruta = raiz / "portafolio" / "articulos" / slug / NOMBRE
        if not ruta.exists():
            print("  FALTA LA PROYECCION  %-52s %s" % (slug, ruta))
            peor = max(peor, 9)
            continue
        try:
            encabezado, cuerpo = separar(ruta.read_text(encoding="utf-8"))
            payload(encabezado, cuerpo, True)
        except Config as error:
            print("  PROYECCION ILEGIBLE  %-52s %s" % (slug, error))
            peor = max(peor, 2)
            continue
        densidad = densidad_es(cuerpo)
        idioma = "EN" if densidad <= UMBRAL_ES_ABSOLUTO else "ES"
        print(
            "  OK                   %-52s %7d B  idioma=%s (%.1f marcas/1000)"
            % (slug, len(cuerpo.encode("utf-8")), idioma, densidad)
        )
        if idioma == "ES":
            print("    el cuerpo sigue en espanol: traducelo antes de enviar")
            peor = max(peor, 7)
    if red:
        try:
            estado, respuesta = transporte("GET", API + "/articles/me/all?per_page=1", valor, None)
        except Exception as error:  # noqa: BLE001 - cualquier fallo de red es RC 8
            print("  RED: no se alcanzo dev.to (%s)" % type(error).__name__, file=sys.stderr)
            return max(peor, 8)
        if estado != 200:
            print("  RED: dev.to respondio %d" % estado, file=sys.stderr)
            return max(peor, fallo_de_api(estado, respuesta))
        print("  RED: dev.to responde y la clave autentica.")
    print(PROCEDIMIENTO)
    if peor == 0:
        print("LISTO: la maquina puede publicar. Paso 3 para ver el payload, paso 4 para enviar.")
    return peor


def main(argv=None, transporte=transporte_urllib) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--raiz", default=".", help="raiz del repositorio")
    p.add_argument("--slug", action="append", default=[], help="slug a publicar (repetible)")
    p.add_argument("--enviar", action="store_true", help="sin esta bandera no se hace ninguna peticion")
    p.add_argument(
        "--archivo",
        help="crea un articulo desde un .md ya en dialecto dev.to (front matter title/canonical_url); exige --publicar o --borrador",
    )
    p.add_argument("--listar", action="store_true", help="lista lo que ya vive en dev.to")
    p.add_argument("--reparar", metavar="SLUG", help="PUT idempotente sobre el articulo ya publicado")
    p.add_argument("--sustituir", metavar="ID", help="reemplaza el cuerpo de un articulo vivo por --cuerpo")
    p.add_argument("--cuerpo", help="archivo con el cuerpo nuevo (para --sustituir)")
    p.add_argument("--titulo", help="titulo nuevo (para --sustituir)")
    p.add_argument("--excusa", help="razon por la que las cifras cambian; sin ella, se rechaza")
    p.add_argument("--canonica", help="URL https a la que el articulo debe declarar como canonica")
    p.add_argument("--borrador", action="store_true", help="publicar como borrador en vez de publico")
    p.add_argument(
        "--publicar",
        action="store_true",
        help="con --reparar: deja el articulo publicado (por defecto la visibilidad no se toca)",
    )
    p.add_argument(
        "--forzar",
        action="store_true",
        help="con --reparar: descarta a proposito los pies que solo viven en dev.to (RC 11 sin esta bandera)",
    )
    p.add_argument("--clave-archivo", help="archivo con la clave (por defecto, la variable de entorno)")
    p.add_argument(
        "--pre-vuelo",
        action="store_true",
        help="verifica que esta maquina puede publicar (proyecciones, idioma y, con --red, la clave)",
    )
    p.add_argument("--red", action="store_true", help="con --pre-vuelo: una lectura para probar la clave")
    p.add_argument(
        "--canonicos",
        action="store_true",
        help="mide a donde apunta la canonica de cada post vivo (RC 10 si es incoherente)",
    )
    p.add_argument(
        "--permitir-es",
        action="store_true",
        help="publicar aunque el cuerpo este en espanol (por defecto se rechaza)",
    )
    try:
        args = p.parse_args(argv)
    except SystemExit as error:
        return 20 if error.code else 0
    publicado = not args.borrador
    # `--reparar` necesita la clave aun en seco: comparar contra el cuerpo remoto
    # exige una lectura. Publicar en seco no abre ninguna conexion.
    necesita_clave = (
        args.enviar
        or args.listar
        or args.canonicos
        or bool(args.reparar)
        or bool(args.sustituir)
        or args.pre_vuelo
    )
    try:
        if args.sustituir and not args.cuerpo and not args.canonica:
            raise Config("--sustituir exige --cuerpo <archivo> o --canonica <url>")
        if args.archivo:
            otros = args.slug or args.reparar or args.sustituir or args.listar or args.canonicos or args.pre_vuelo
            if otros:
                raise Config(
                    "--archivo crea un articulo y se basta: no se combina con"
                    " --slug/--reparar/--sustituir/--listar/--canonicos/--pre-vuelo"
                )
            if not (args.publicar or args.borrador):
                raise Config(
                    "--archivo exige declarar la visibilidad: --borrador (no sale a la luz) o --publicar"
                )
        if necesita_clave:
            valor, origen = clave(args.clave_archivo)
            print("clave %s %s" % (origen, describir_clave(valor)))
        else:
            valor = ""
            print("SECO: se imprime el payload, no se abre ninguna conexion.")
        if args.listar:
            return listar(valor, transporte)
        if args.canonicos:
            return canonicos(Path(args.raiz).resolve(), valor, transporte)
        if args.pre_vuelo:
            raiz = Path(args.raiz).resolve()
            slugs = args.slug or slugs_en(raiz)
            if not slugs:
                raise Config("no hay articulos en ingles que verificar")
            return pre_vuelo(raiz, slugs, valor, transporte, args.red)
        if args.sustituir:
            return sustituir(
                args.sustituir,
                Path(args.cuerpo).expanduser() if args.cuerpo else None,
                valor,
                transporte,
                args.enviar,
                args.titulo,
                args.excusa,
                args.canonica,
            )
        raiz = Path(args.raiz).resolve()
        if args.archivo:
            return publicar_archivo(
                Path(args.archivo).expanduser(),
                valor,
                transporte,
                bool(args.publicar),
                args.enviar,
                args.permitir_es,
            )
        if args.reparar:
            if args.publicar and args.borrador:
                raise Config("--publicar y --borrador se contradicen: elige uno")
            # Ninguno de los dos: la visibilidad del articulo vivo no se toca.
            declarada = True if args.publicar else (False if args.borrador else None)
            return reparar(raiz, args.reparar, valor, transporte, declarada, args.enviar, args.forzar)
        slugs = args.slug or slugs_en(raiz)
        if not slugs:
            raise Config("no hay articulos en ingles que publicar")
        peor = 0
        for slug in slugs:
            peor = max(peor, publicar(raiz, slug, valor, transporte, publicado, args.enviar, args.permitir_es))
        return peor
    except Config as error:
        print("CONFIG: %s" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
