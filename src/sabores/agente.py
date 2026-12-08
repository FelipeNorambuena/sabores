"""Orquestador del agente Sabores: une memoria, planificación, ejecución con herramientas y respuesta final.

Flujo por mensaje: recuperar contexto -> decidir modo (directo / plan) -> ejecutar pasos -> detectar
condiciones -> replanificar si corresponde -> redactar respuesta -> guardar memoria y traza.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage

from .config import Config, crear_embeddings, crear_llm, limitador
from .datos import BaseDatos
from .ejecutor import Ejecutor, ResultadoPaso, texto_de
from .herramientas import crear_herramientas
from .memoria import MemoriaCortoPlazo, MemoriaLargoPlazo
from .observabilidad import Trazador
from .planificador import Paso, Planificador

# Prompt de sistema de la EP1, extendido con el uso de herramientas
PROMPT_SISTEMA = """Eres el asistente de Sabores Conscientes. Recomiendas platos de la carta según las
restricciones alimentarias del cliente y gestionas sus pedidos. Usa SOLO información que entreguen las
herramientas (no inventes ingredientes ni alérgenos).

Reglas:
1. Si el cliente declara alergias, intolerancias o dietas, guárdalas con guardar_perfil_alimentario.
2. buscar_platos encuentra platos parecidos, pero NO excluye alérgenos: antes de recomendar aplica
   filtrar_platos_seguros con TODAS las restricciones del perfil.
3. Antes de registrar un pedido, verifica disponibilidad; crear_pedido valida seguridad otra vez.
4. Si ninguna opción es segura, hay ambigüedad o la alergia es severa, deriva al personal.
5. Fuera del dominio del restaurante, declina con amabilidad.

Contexto del cliente:
{contexto}"""

PROMPT_RESPUESTA = """Redacta la respuesta final al cliente en español, con tono cercano y breve (formato apto
para WhatsApp). Menciona el nombre exacto de cada plato y por qué cumple la restricción. Si hubo derivación al
personal o un pedido, entrega el número. No agregues información que no esté en los resultados.

Mensaje del cliente: {mensaje}

Resultados de la ejecución:
{resultados}"""


# Reglas extra del perfil optimizado: el baseline sustituía un plato agotado sin avisar y creaba un pedido no pedido
REGLA_SUSTITUCION = """
6. Nunca registres un pedido de un plato distinto al que el cliente pidió expresamente. Si el plato pedido está
   agotado o fue rechazado, díselo con claridad y propone alternativas; el cliente decide."""

REGLA_RESPUESTA = """
Si algún resultado indica AGOTADO o RECHAZADO, dilo explícitamente (qué plato y por qué) y ofrece alternativas
antes de pedir confirmación. Nunca presentes como pedido un plato que el cliente no pidió."""

# Herramientas de solo lectura: repetirlas en el mismo turno, sin cambios de condición, no aporta información
HERRAMIENTAS_LECTURA = {"buscar_platos", "filtrar_platos_seguros", "consultar_disponibilidad", "consultar_plato",
                        "consultar_normativa"}

# Con la fuente externa encendida: la normativa informa y se cita, pero nunca reemplaza la regla de seguridad en código.
REGLA_NORMATIVA = """
- Si el cliente pregunta por la normativa sanitaria chilena (alérgenos de declaración obligatoria, alimentos
  «libres de gluten»), usa consultar_normativa y menciona el nombre de la norma que cita. La normativa solo informa:
  nunca la uses para declarar seguro un plato; eso lo decide filtrar_platos_seguros."""


class AgenteSabores:
    def __init__(self, cfg: Config, cliente: str, sesion: str, db: BaseDatos, memoria: MemoriaLargoPlazo,
                 llm_planificador, llm_ejecutor, ruta_traza: Path | None = None,
                 trazador: Trazador | None = None):
        self.cfg, self.cliente, self.db, self.memoria = cfg, cliente, db, memoria
        self.llm = llm_planificador
        self.corto = MemoriaCortoPlazo(db.con, sesion, cfg.ventana_turnos, llm_resumen=llm_planificador)
        herramientas = crear_herramientas(db, memoria, cliente, k=cfg.k_recuperacion, perfil_en_busqueda=cfg.optimizado,
                                          normativa=cfg.usar_normativa, k_normativa=cfg.k_normativa)
        self.ejecutor = Ejecutor(llm_ejecutor, herramientas, cfg.max_iteraciones_paso)
        self.planificador = Planificador(llm_planificador, [h.name for h in herramientas], optimizado=cfg.optimizado)
        self.ruta_traza = ruta_traza
        self.traza: list[dict] = []
        # Observabilidad: el callback registra cada llamada al LLM y a herramientas como un span
        self.trazador = trazador or Trazador(sesion=sesion, cliente=cliente)
        # Engancha los callbacks de LangChain a ambos modelos y a todas las herramientas: cada llamada se registra
        # como span sin modificar el código de las herramientas.
        self.trazador.instrumentar(llm_planificador, llm_ejecutor, *herramientas)

    # --- contexto: memoria de largo plazo + resumen de corto plazo ---
    def contexto(self, mensaje: str) -> str:
        perfil = self.db.perfil(self.cliente)
        with self.trazador.span("recuperacion", "memoria_largo_plazo"):
            recuerdos = self.memoria.recuperar(mensaje, self.cliente, k=3)
        lineas = [
            f"Perfil alimentario guardado: alérgenos={perfil['alergenos'] or 'ninguno'}, "
            f"dietas={perfil['dietas'] or 'ninguna'}, alergia_severa={perfil['alergia_severa']}",
            "Recuerdos relevantes: " + ("; ".join(d.page_content for d in recuerdos) or "ninguno"),
        ]
        if self.corto.resumen():
            lineas.append(f"Resumen de la conversación: {self.corto.resumen()}")
        return "\n".join(lineas)

    def _registrar(self, evento: str, **datos) -> None:
        self.traza.append({"evento": evento, **datos})
        if evento in ("modo", "plan", "replanificacion", "fin_por_derivacion", "derivacion_por_limite"):
            resumen = {"modo": datos.get("modo"), "n_pasos": len(datos.get("pasos", datos.get("nuevos_pasos", [])) or []),
                       "condicion": str(datos.get("condicion", ""))[:200]}
            self.trazador.evento(evento, **{k: v for k, v in resumen.items() if v not in (None, "", 0)})

    # --- ciclo principal ---
    def responder(self, mensaje: str) -> str:
        # Un turno = una traza (trace_id). Todo lo que ocurra dentro cuelga de ella como spans medidos.
        with self.trazador.turno(mensaje) as turno:
            respuesta = self._responder(mensaje)
            eventos = [e["evento"] for e in self.traza]
            turno.attrs.update(modo=next((e["modo"] for e in self.traza if e["evento"] == "modo"), None),
                               derivado=any(e.startswith(("fin_por", "derivacion_por")) for e in eventos),
                               largo_respuesta=len(respuesta))
            return respuesta

    def _responder(self, mensaje: str) -> str:
        self.traza = []
        # 0) Contexto del cliente: perfil guardado + recuerdos semánticos (FAISS) + resumen de lo hablado antes.
        contexto = self.contexto(mensaje)
        self._registrar("contexto", contexto=contexto)
        # Prompt de sistema del turno: reglas fijas + contexto. El perfil optimizado agrega la regla de no sustituir pedidos.
        sistema = (PROMPT_SISTEMA.format(contexto=contexto) + (REGLA_SUSTITUCION if self.cfg.optimizado else "")
                   + (REGLA_NORMATIVA if self.cfg.usar_normativa else ""))
        historial = self.corto.mensajes()

        # 1) Router: ¿basta una respuesta directa (0 o 1 herramienta) o hay que armar un plan de varias etapas?
        decision = self.planificador.decidir_modo(mensaje)
        self._registrar("modo", **decision)
        if decision["modo"] == "directo":
            paso0 = Paso(id=0, descripcion=mensaje)
            res = self._ejecutar_paso(paso0, sistema, [*historial, HumanMessage(mensaje)])
            completados = [self._resultado(paso0, res)]
        else:
            completados = self._ejecutar_plan(mensaje, sistema, contexto, historial)

        # 3) Se juntan los resultados de todos los pasos: la respuesta final solo puede apoyarse en ellos (no inventar).
        resultados = "\n".join(f"- Paso {c['paso']['id']} ({c['paso']['descripcion']}): {c['salida']} "
                               f"| observaciones: {c['observaciones']}" for c in completados)
        prompt_respuesta = PROMPT_RESPUESTA.format(mensaje=mensaje, resultados=resultados)
        respuesta = texto_de(self.llm.invoke([SystemMessage(sistema), *historial, HumanMessage(
            prompt_respuesta + (REGLA_RESPUESTA if self.cfg.optimizado else ""))]).content)
        # 4) Se guarda el turno en la memoria de corto plazo y la traza del turno para auditoría.
        self.corto.guardar_turno(mensaje, respuesta)
        self._registrar("respuesta", texto=respuesta)
        self._guardar_traza(mensaje)
        return respuesta

    def _ejecutar_plan(self, mensaje: str, sistema: str, contexto: str, historial) -> list[dict]:
        plan = self.planificador.crear_plan(mensaje, contexto)
        self._registrar("plan", objetivo=plan.objetivo, pasos=[p.model_dump() for p in plan.pasos])
        pendientes, completados, replanificaciones = list(plan.pasos), [], 0
        consultadas: set[str] = set()   # herramientas de lectura ya usadas desde la última condición nueva
        # Bucle Plan-and-Execute: toma el siguiente paso pendiente; si una herramienta informa una condición nueva,
        # se replanifica los pasos que faltan.
        while pendientes:
            paso = pendientes.pop(0)
            # Optimización: no repetir una consulta de solo lectura si nada cambió desde la última (ahorra tokens y cuota).
            if self.cfg.optimizado and paso.herramienta in HERRAMIENTAS_LECTURA and paso.herramienta in consultadas:
                self._registrar("paso_omitido", paso=paso.id, herramienta=paso.herramienta)
                completados.append({"paso": paso.model_dump(), "salida": "Omitido: ya se consultó en este turno.",
                                    "observaciones": []})
                continue
            previos = "\n".join(f"- {c['paso']['descripcion']}: {c['salida']} {c['observaciones']}"
                                for c in completados) or "(ninguno)"
            instruccion = (f"Solicitud original del cliente: {mensaje}\n"
                           f"Ejecuta SOLO este paso del plan: {paso.descripcion}"
                           + (f" (herramienta sugerida: {paso.herramienta})" if paso.herramienta else "")
                           + f"\nResultados de pasos anteriores:\n{previos}")
            res = self._ejecutar_paso(paso, sistema, [*historial, HumanMessage(instruccion)])
            completados.append(self._resultado(paso, res))
            consultadas |= {ll["herramienta"] for ll in res.llamadas if ll["herramienta"] in HERRAMIENTAS_LECTURA}
            # ¿Alguna herramienta devolvió ERROR, AGOTADO, RECHAZADO o DERIVADO? Esa etiqueta (y no el criterio del modelo)
            # decide si hay que replanificar.
            condicion = res.condicion()
            if condicion is None:
                continue
            if condicion.startswith("DERIVADO"):
                # Protocolo de derivación: el caso pasa a una persona y el agente no sigue actuando solo
                self._registrar("fin_por_derivacion", condicion=condicion)
                break
            # Tope de replanificaciones: evita bucles infinitos; si se agota, el caso pasa a una persona.
            if replanificaciones >= self.cfg.max_replanificaciones:
                caso = self.db.derivar(self.cliente, "informacion_insuficiente",
                                       f"Límite de replanificación alcanzado. Última condición: {condicion}")
                completados.append({"paso": {"id": -1, "descripcion": "Derivación automática"},
                                    "salida": f"DERIVADO: caso {caso}", "observaciones": [condicion]})
                self._registrar("derivacion_por_limite", condicion=condicion, caso=caso)
                break
            replanificaciones += 1
            consultadas.clear()   # la condición nueva (p. ej. plato agotado) exige volver a consultar
            pendientes = self.planificador.replanificar(plan.objetivo, completados, pendientes, condicion)
            self._registrar("replanificacion", numero=replanificaciones, condicion=condicion,
                            nuevos_pasos=[p.model_dump() for p in pendientes])
        return completados

    def _ejecutar_paso(self, paso: Paso, sistema: str, mensajes) -> ResultadoPaso:
        # Cada paso es un span: queda medido (duración, tokens, herramientas usadas) en logs/trazas.jsonl.
        with self.trazador.span("paso", f"paso_{paso.id}", descripcion=paso.descripcion[:120],
                                herramienta_sugerida=paso.herramienta) as sp:
            # Perfil optimizado: el modelo solo ve la herramienta del paso (+ derivar): ~1.000 tokens menos por llamada
            solo = ({paso.herramienta, "derivar_a_personal"} if self.cfg.optimizado and paso.herramienta else None)
            res = self.ejecutor.ejecutar(sistema, mensajes, solo=solo)
            sp.attrs["n_llamadas"] = len(res.llamadas)
            if res.condicion():
                sp.attrs["estado_span"] = "alerta"
            return res

    def _resultado(self, paso: Paso, res: ResultadoPaso) -> dict:
        datos = {"paso": paso.model_dump(), "salida": res.salida, "observaciones": res.observaciones}
        self._registrar("paso", **datos, llamadas=res.llamadas)
        return datos

    def _guardar_traza(self, mensaje: str) -> None:
        """Observabilidad: cada turno queda en un JSONL para auditar por qué el agente decidió algo."""
        if not self.ruta_traza:
            return
        self.ruta_traza.parent.mkdir(parents=True, exist_ok=True)
        with self.ruta_traza.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"fecha": datetime.now().isoformat(timespec="seconds"), "cliente": self.cliente,
                                "mensaje": mensaje, "traza": self.traza}, ensure_ascii=False) + "\n")


def construir_agente(cliente: str, sesion: str | None = None, cfg: Config | None = None,
                     llm_planificador=None, llm_ejecutor=None, embeddings=None, persistir: bool = True) -> AgenteSabores:
    """Fábrica usada por el Colab y las pruebas. Sin argumentos de modelo, usa Gemini según .env/Secrets."""
    cfg = cfg or Config()
    llm_planificador = llm_planificador or crear_llm(cfg.modelo_planificador, cfg)
    llm_ejecutor = llm_ejecutor or crear_llm(cfg.modelo_ejecutor, cfg)
    embeddings = embeddings or crear_embeddings(cfg)
    db = BaseDatos(cfg.data_dir / "sabores.db" if persistir else ":memory:", carta=cfg.carta)
    memoria = MemoriaLargoPlazo(embeddings, cfg.data_dir / "faiss" if persistir else None)
    memoria.indexar_carta(db.platos())
    if cfg.usar_normativa:   # fuente externa del RAG: textos oficiales del Minsal, indexados aparte de la carta
        memoria.indexar_normativa(json.loads(cfg.normativa.read_text(encoding="utf-8")))
    sesion = sesion or cliente
    trazador = Trazador(ruta=cfg.logs_dir / "trazas.jsonl" if persistir else None, sesion=sesion, cliente=cliente,
                        limitador=limitador(cfg))
    return AgenteSabores(cfg, cliente, sesion, db, memoria, llm_planificador, llm_ejecutor,
                         ruta_traza=cfg.data_dir / "traza.jsonl" if persistir else None, trazador=trazador)
