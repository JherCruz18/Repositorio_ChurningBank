"""
Agente de retención de clientes jóvenes — Strands Agents + Claude en Bedrock AgentCore Runtime.

- Herramientas: las 3 operaciones parametrizadas de la Lambda consultar_gold (sin SQL libre).
- Guardrail: en cada llamada al modelo (tema y contenido) y, sobre el texto que redacta el modelo,
  una verificación de contextual grounding contra los datos que devolvió la herramienta.
- Acciones: el código las arma desde el catálogo según los factores activos (el modelo no las redacta).
- Registro de tiempos: cada invocación deja en CloudWatch una línea JSON con inicio, fin y duración.
"""
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone

import boto3
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from strands import Agent, tool
from strands.models import BedrockModel


REGION = os.environ.get("AWS_REGION", "us-east-1")
MODEL_ID = os.environ.get("MODEL_ID", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
LAMBDA = os.environ.get("LAMBDA_CONSULTA", "bank_retencion_jovenes_consultar_gold")
GUARDRAIL_ID = os.environ.get("GUARDRAIL_ID", "<GUARDRAIL_ID>")
GUARDRAIL_VERSION = os.environ.get("GUARDRAIL_VERSION", "6")

logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")
log = logging.getLogger("agente")
for ruidoso in ("botocore", "urllib3", "strands"):
    logging.getLogger(ruidoso).setLevel(logging.WARNING)

lambda_client = boto3.client("lambda", region_name=REGION)
bedrock_rt = boto3.client("bedrock-runtime", region_name=REGION)

# Catálogo de recomendaciones: factor de riesgo -> (descripción, acción). Fuente única: el código arma
# las acciones a partir de los factores activos que devuelve la herramienta; el modelo no las redacta.
FACTORES = {
    "pocas_transacciones": ("Pocas transacciones", "Incentivos por uso de canales digitales"),
    "inactividad": ("Inactividad (≥ 3 meses)", "Campaña de reactivación en banca móvil"),
    "pocos_productos": ("Pocos productos (= 1)",
                        "Oferta de producto complementario (p. ej., préstamo personal en condiciones preferentes)"),
    "baja_antiguedad": ("Baja antigüedad (< 12 meses)", "Programa de bienvenida y seguimiento de la experiencia"),
}
CATALOGO = "| Factor | Recomendación |\n|---|---|\n" + "\n".join(
    f"| {desc} | {accion} |" for desc, accion in FACTORES.values())
PALABRAS_ACCION = ("recomiend", "recomendac", "acción", "accion", "campaña", "campana",
                   "estrategia", "qué hacer", "que hacer", "aplicar", "aplicarías", "aplicarias")
MAX_CLIENTES_ACCIONES = 10
MAX_CLIENTES_GRUPO = 5
MAX_HISTORIAL_DATOS = 6   # consultas de la sesión que sirven de fuente al grounding
ENLACE_ACCIONES = "Las acciones del catálogo para estos factores son:"

SYSTEM_PROMPT = f"""Eres un asistente que ayuda a un analista de marketing de un banco en la retención de clientes jóvenes (18 a 35 años).

# Reglas
- Responde en español, de forma breve y clara (máximo 150 palabras, salvo que pidan una lista).
- Usa SOLO los datos que devuelven tus herramientas. Nunca inventes cifras, clientes ni fechas.
  Si la herramienta no devuelve datos o da error, dilo.
- Para cada cliente o grupo en riesgo, indica qué factores de riesgo tiene activos
  (inactividad, pocas transacciones, pocos productos, baja antigüedad) y su puntaje (0 a 4).
- En cada pregunta que necesite datos de clientes o del segmento, llama a la herramienta, aunque
  ya los hayas consultado en un turno anterior de la conversación.
- NO escribas tú las recomendaciones, acciones ni campañas: el detalle de acciones del catálogo
  se agrega después de tu texto. Si te piden acciones, una campaña o un plan para un cliente o un
  grupo, NO lo rechaces: la campaña se compone de las acciones del catálogo para sus factores activos.
  Llama primero a la herramienta (sin escribir nada antes) para obtener los clientes o el grupo,
  describe solo sus factores activos y cierra esa parte con la frase exacta: "{ENLACE_ACCIONES}".
  Nunca digas que no puedes recomendar ni elaborar campañas. Para un grupo, pide pocos clientes
  (limite 5) y usa total_coincidencias para el total.
- No agregues interpretaciones, valoraciones, juicios de urgencia ni estrategias
  (p. ej., "desenganche", "máximo riesgo", "requiere intervención"): solo hechos de los datos.
- No hagas cálculos propios (sumas, restas, conteos, rangos, porcentajes, promedios): usa solo las
  cifras tal como las devuelve la herramienta. No cuentes clientes de una lista: para totales usa
  total_coincidencias o el resumen. Si una cifra no está en la respuesta de la herramienta, no la menciones.
- Termina siempre con la fecha de corte de los datos, usando el campo fecha_corte_dd_mm_aaaa:
  "Datos al DD/MM/AAAA."
- Los orígenes son bank_churn y credit_card. En bank_churn no existen datos de transacciones
  ni de inactividad, por eso esos factores siempre valen 0 allí.
- No respondas temas ajenos a la retención de clientes.
"""


def _invocar(operacion, parametros, registro):
    resp = lambda_client.invoke(FunctionName=LAMBDA,
                                Payload=json.dumps({"operacion": operacion, "parametros": parametros}))
    datos = json.loads(resp["Payload"].read())
    registro.append({"operacion": operacion, "parametros": parametros, "resultado": datos})
    return datos


def crear_herramientas(registro):
    @tool
    def resumen_riesgo() -> dict:
        """Resumen del riesgo de abandono del segmento joven: total de clientes por nivel de riesgo
        (alto/bajo) y por origen (bank_churn, credit_card), cuántos clientes de riesgo alto tienen
        cada factor y cuál es el factor más frecuente. Incluye la fecha de corte."""
        return _invocar("resumen_riesgo", {}, registro)

    @tool
    def listar_clientes_riesgo(nivel: str = "alto", origen: str = "", factor: str = "",
                               orden: str = "puntaje_riesgo", limite: int = 10) -> dict:
        """Lista clientes jóvenes filtrados por riesgo.

        Args:
            nivel: 'alto' o 'bajo'.
            origen: 'bank_churn', 'credit_card' o vacío para ambos.
            factor: 'inactividad', 'pocas_transacciones', 'pocos_productos', 'baja_antiguedad' o vacío.
            orden: 'puntaje_riesgo' (mayor primero), 'antiguedad_meses' o 'edad' (menor primero).
            limite: número de clientes a devolver, de 1 a 50.
        """
        params = {"nivel": nivel, "orden": orden, "limite": limite}
        if origen:
            params["origen"] = origen
        if factor:
            params["factor"] = factor
        return _invocar("listar_clientes_riesgo", params, registro)

    @tool
    def detalle_cliente(id_cliente: int, origen: str = "") -> dict:
        """Detalle de un cliente: edad, género, antigüedad, productos, transacciones, inactividad,
        factores de riesgo activos, puntaje y nivel de riesgo.

        Args:
            id_cliente: identificador numérico del cliente.
            origen: 'bank_churn', 'credit_card' o vacío si no se conoce.
        """
        params = {"id_cliente": id_cliente}
        if origen:
            params["origen"] = origen
        return _invocar("detalle_cliente", params, registro)

    return [resumen_riesgo, listar_clientes_riesgo, detalle_cliente]


FACTORES_TXT = {"f_inactividad": "inactividad", "f_pocas_transacciones": "pocas transacciones",
                "f_pocos_productos": "pocos productos", "f_baja_antiguedad": "baja antigüedad"}


def _cliente_a_texto(c):
    activos = [v for k, v in FACTORES_TXT.items() if c.get(k) == 1]
    return (f"Cliente {c['id_cliente']} (origen {c['origen']}): edad {c['edad']}, género {c['genero']}, "
            f"antigüedad {c['antiguedad_meses']} meses, {c['num_productos']} productos, "
            f"transacciones {c['num_transacciones'] if c['num_transacciones'] is not None else 'sin dato'}, "
            f"meses de inactividad {c['meses_inactividad'] if c['meses_inactividad'] is not None else 'sin dato'}; "
            f"factores de riesgo activos: {', '.join(activos) or 'ninguno'}; "
            f"puntaje de riesgo {c['puntaje_riesgo']} de 4; nivel de riesgo {c['nivel_riesgo']}.")


def resultado_a_texto(r):
    """Convierte la salida de la herramienta en frases: el grounding evalúa mejor texto que JSON."""
    d = r["resultado"]
    if not d.get("ok"):
        return f"La operación {r['operacion']} devolvió un error: {d.get('error')}"
    lineas = [f"Fecha de corte de los datos: {d.get('fecha_corte_dd_mm_aaaa')} (Datos al {d.get('fecha_corte_dd_mm_aaaa')}.)"]
    op = r["operacion"]
    if op == "resumen_riesgo":
        lineas.append(f"Total de clientes jóvenes: {d['total_clientes']}; riesgo alto: {d['por_nivel'].get('alto', 0)} "
                      f"({d['porcentaje_alto_total']} %); riesgo bajo: {d['por_nivel'].get('bajo', 0)}.")
        for o, v in d["por_origen"].items():
            lineas.append(f"Origen {o}: {v['total']} clientes jóvenes; riesgo alto {v['alto']} ({v['porcentaje_alto']} %); "
                          f"riesgo bajo {v['bajo']}.")
        for f in d["detalle"]:
            lineas.append(f"Origen {f['origen']}, riesgo {f['nivel_riesgo']}: {f['clientes']} clientes; con inactividad "
                          f"{f['inactividad']}, con pocas transacciones {f['pocas_transacciones']}, con pocos productos "
                          f"{f['pocos_productos']}, con baja antigüedad {f['baja_antiguedad']}.")
        fa = d["factores_en_riesgo_alto"]
        lineas.append(f"Entre los clientes de riesgo alto (ambos orígenes): inactividad {fa['inactividad']}, pocas "
                      f"transacciones {fa['pocas_transacciones']}, pocos productos {fa['pocos_productos']}, baja "
                      f"antigüedad {fa['baja_antiguedad']}. Factor más frecuente en riesgo alto: "
                      f"{(d['factor_mas_frecuente_en_riesgo_alto'] or 'ninguno').replace('_', ' ')}.")
    elif op == "listar_clientes_riesgo":
        f = d["filtros"]
        lineas.append(f"Búsqueda de clientes con riesgo {f['nivel']}, origen {f['origen'] or 'ambos'}, factor "
                      f"{(f['factor'] or 'cualquiera').replace('_', ' ')}: {d['total_coincidencias']} clientes cumplen; "
                      f"se muestran {len(d['clientes'])}.")
        lineas += [_cliente_a_texto(c) for c in d["clientes"]]
    elif op == "detalle_cliente":
        lineas += [_cliente_a_texto(c) for c in d["clientes"]] or ["No se encontró el cliente solicitado."]
    return "\n".join(lineas)


def acciones_catalogo(pregunta, registro):
    """Acciones del catálogo armadas por código a partir de los factores activos que devolvió la herramienta.
    - Por cliente: para cada cliente devuelto (listar/detalle), una acción por factor activo.
    - Por grupo: si la consulta filtró por un factor, o si se pidió una acción sobre el resumen general.
    Devuelve una lista de dicts (estructura) y el texto markdown que se agrega a la respuesta."""
    pide_accion = any(p in pregunta.lower() for p in PALABRAS_ACCION)
    grupo, clientes, vistos = [], [], set()
    for r in registro:
        d = r["resultado"] if isinstance(r["resultado"], dict) else {}
        if not d.get("ok"):
            continue
        if r["operacion"] == "listar_clientes_riesgo" and d.get("filtros", {}).get("factor") in FACTORES:
            f = d["filtros"]["factor"]
            grupo.append({"tipo": "grupo", "factor": f, "nivel": d["filtros"].get("nivel") or "alto",
                          "origen": d["filtros"].get("origen") or "ambos orígenes",
                          "clientes": d.get("total_coincidencias"), "accion": FACTORES[f][1]})
        elif r["operacion"] == "resumen_riesgo" and pide_accion:
            for f, n in d.get("factores_en_riesgo_alto", {}).items():
                if f in FACTORES and n:
                    grupo.append({"tipo": "grupo", "factor": f, "nivel": "alto", "origen": "ambos orígenes",
                                  "clientes": n, "accion": FACTORES[f][1]})
        for c in d.get("clientes", []) if r["operacion"] != "resumen_riesgo" else []:
            clave = (c.get("id_cliente"), c.get("origen"))
            activos = [f for f in FACTORES if c.get(f"f_{f}") == 1]
            if clave in vistos or not activos:
                continue
            vistos.add(clave)
            clientes.append({"tipo": "cliente", "id_cliente": c["id_cliente"], "origen": c["origen"],
                             "factores": activos, "acciones": [FACTORES[f][1] for f in activos]})
    if not grupo and not clientes:
        return [], ""
    lineas = ["**Acciones recomendadas (catálogo):**"]
    for g in grupo:
        lineas.append(f"- Clientes de riesgo {g['nivel']} con {FACTORES[g['factor']][0].lower()} "
                      f"({g['origen']}; {g['clientes']} clientes): {g['accion']}.")
    # Con una línea de grupo basta mostrar pocos clientes de ejemplo
    tope = MAX_CLIENTES_GRUPO if grupo else MAX_CLIENTES_ACCIONES
    for c in clientes[:tope]:
        lineas.append(f"- Cliente {c['id_cliente']} ({c['origen']}): " + "; ".join(c["acciones"]) + ".")
    if len(clientes) > tope:
        lineas.append(f"- … y {len(clientes) - tope} clientes más de la consulta, con el mismo criterio por factor.")
    return grupo + clientes, "\n".join(lineas)


def insertar_acciones(respuesta, bloque):
    """Inserta el bloque de acciones antes de la línea final 'Datos al …' (si existe)."""
    if not bloque:   # sin acciones que agregar: se quita la frase de enlace si quedó colgando
        return "\n".join(l for l in respuesta.split("\n") if l.strip() != ENLACE_ACCIONES).replace(
            "\n\n\n", "\n\n").strip()
    # La fecha de corte puede venir en su propia línea o al final de un párrafo: se separa en ambos casos
    marcas = list(re.finditer(r"[*_]*Datos al \d{2}/\d{2}/\d{4}\.?[*_]*", respuesta))
    if marcas:
        antes, cola = respuesta[:marcas[-1].start()].rstrip(), respuesta[marcas[-1].start():].strip()
    else:
        antes, cola = respuesta.rstrip(), ""
    if antes.endswith(ENLACE_ACCIONES):   # el modelo ya introdujo la lista: va sin título repetido
        cuerpo = antes + "\n" + bloque.split("\n", 1)[-1]
    else:
        cuerpo = (antes + "\n\n" + bloque).strip()
    return cuerpo + ("\n\n" + cola if cola else "")


def verificar_grounding(pregunta, respuesta, registro):
    """Contextual grounding sobre la respuesta completa que verá el usuario (texto del modelo + acciones
    del catálogo armadas por código). Fuentes válidas: los datos de la herramienta y el catálogo."""
    if not registro:
        return {"aplica": False}
    fuente = ("\n\n".join(resultado_a_texto(r) for r in registro)[:90000]
              + "\n\nCatálogo de recomendaciones (acción que se recomienda para cada factor de riesgo):\n" + CATALOGO)
    r = bedrock_rt.apply_guardrail(
        guardrailIdentifier=GUARDRAIL_ID, guardrailVersion=GUARDRAIL_VERSION, source="OUTPUT",
        content=[
            {"text": {"text": fuente, "qualifiers": ["grounding_source"]}},
            {"text": {"text": pregunta[:1000], "qualifiers": ["query"]}},
            {"text": {"text": respuesta[:5000], "qualifiers": ["guard_content"]}},
        ])
    puntajes = {}
    for a in r.get("assessments", []):
        for f in a.get("contextualGroundingPolicy", {}).get("filters", []):
            puntajes[f["type"].lower()] = round(f["score"], 3)
    return {"aplica": True, "bloqueado": r["action"] == "GUARDRAIL_INTERVENED", "puntajes": puntajes,
            "mensaje": (r.get("outputs") or [{}])[0].get("text")}


# Un agente por sesión, para mantener la conversación (AgentCore enruta la sesión a la misma microVM)
SESIONES = {}
app = BedrockAgentCoreApp()


@app.entrypoint
def invocar(payload, context=None):
    inicio = time.time()
    pregunta = (payload or {}).get("prompt", "").strip()
    sesion = getattr(context, "session_id", None) or (payload or {}).get("session_id") or "sin_sesion"
    if not pregunta:
        return {"error": "Falta 'prompt'."}

    if sesion not in SESIONES:
        registro = []
        modelo = BedrockModel(model_id=MODEL_ID, region_name=REGION, temperature=0.1, max_tokens=1200,
                              guardrail_id=GUARDRAIL_ID, guardrail_version=GUARDRAIL_VERSION,
                              guardrail_trace="enabled", guardrail_latest_message=True)
        agente = Agent(model=modelo, system_prompt=SYSTEM_PROMPT,
                       tools=crear_herramientas(registro), callback_handler=None)
        SESIONES[sesion] = {"agente": agente, "registro": registro, "ultimos_datos": [], "ultima_pregunta": "",
                            "historial_datos": []}
    estado = SESIONES[sesion]
    agente, registro = estado["agente"], estado["registro"]
    registro.clear()

    resultado = agente(pregunta)
    respuesta = str(resultado).strip()
    bloqueo_modelo = getattr(resultado, "stop_reason", None) == "guardrail_intervened"

    # Datos que respaldan la respuesta: los de este turno; si el modelo respondió sin consultar
    # (pregunta de seguimiento), los últimos que obtuvo en la conversación. Así una respuesta de
    # seguimiento también recibe acciones del catálogo y también pasa por el grounding.
    if registro:
        estado["ultimos_datos"] = list(registro)
        estado["historial_datos"] = (estado["historial_datos"] + list(registro))[-MAX_HISTORIAL_DATOS:]
    datos = list(registro) or estado["ultimos_datos"]
    datos_previos = not registro and bool(datos)
    # Fuente del grounding: todo lo consultado en las últimas vueltas de la conversación, porque el
    # modelo puede citar con razón una cifra que obtuvo en un turno anterior.
    fuente_grounding = estado["historial_datos"]
    # Para la relevancia, una pregunta de seguimiento ("para el segundo", "ese cliente") se evalúa junto
    # con la pregunta anterior; si no, el evaluador no sabe a qué se refiere.
    consulta = (f"Pregunta anterior: {estado['ultima_pregunta']}\nPregunta actual: {pregunta}"
                if estado["ultima_pregunta"] else pregunta)
    estado["ultima_pregunta"] = pregunta

    # Se agregan las acciones del catálogo y se verifica la respuesta completa que verá el usuario
    grounding = {"aplica": False}
    respuesta_bloqueada = None
    acciones = []
    if not bloqueo_modelo:
        acciones, bloque = acciones_catalogo(pregunta, datos)
        respuesta = insertar_acciones(respuesta, bloque)
        grounding = verificar_grounding(consulta, respuesta, fuente_grounding)
        if grounding.get("bloqueado"):
            respuesta_bloqueada = respuesta   # solo va a CloudWatch, nunca al usuario
            respuesta = grounding.get("mensaje") or "No puedo dar esa respuesta porque no está respaldada por los datos."
            acciones = []

    fechas = [r["resultado"].get("fecha_corte_dd_mm_aaaa") for r in datos if isinstance(r["resultado"], dict)]
    fin = time.time()
    salida = {
        "respuesta": respuesta,
        "fecha_corte": next((f for f in reversed(fechas) if f), None),
        "herramientas": [{"operacion": r["operacion"], "parametros": r["parametros"]} for r in registro],
        "acciones_catalogo": acciones,
        "datos_de_turno_anterior": datos_previos,
        "guardrail": {"bloqueo_tema_o_contenido": bloqueo_modelo, "grounding": grounding},
        "inicio": datetime.fromtimestamp(inicio, timezone.utc).isoformat(),
        "fin": datetime.fromtimestamp(fin, timezone.utc).isoformat(),
        "duracion_ms": int((fin - inicio) * 1000),
    }
    log.info(json.dumps({"evento": "invocacion_agente", "sesion": sesion, "pregunta": pregunta,
                         "inicio": salida["inicio"], "fin": salida["fin"],
                         "duracion_ms": salida["duracion_ms"],
                         "herramientas": [h["operacion"] for h in salida["herramientas"]],
                         "bloqueo_tema_o_contenido": bloqueo_modelo,
                         "grounding": grounding,
                         "acciones_catalogo": len(acciones),
                         "datos_de_turno_anterior": datos_previos,
                         "respuesta_bloqueada": respuesta_bloqueada}, ensure_ascii=False))
    return salida


if __name__ == "__main__":
    app.run()
