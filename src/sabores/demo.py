"""Utilidades para la demo: mostrar la traza de decisiones y simular condiciones cambiantes."""
from __future__ import annotations

import json
import time


def mostrar_traza(agente) -> None:
    """Imprime, en orden, qué decidió el agente en el último turno (modo, plan, pasos, replanificaciones)."""
    for e in agente.traza:
        tipo = e["evento"]
        if tipo == "contexto":
            print("🧠 CONTEXTO RECUPERADO\n   " + e["contexto"].replace("\n", "\n   "))
        elif tipo == "modo":
            print(f"🧭 MODO: {e['modo']} ({e.get('motivo', '')})")
        elif tipo == "plan":
            print(f"🗺️  PLAN: {e['objetivo']}")
            for p in e["pasos"]:
                print(f"   {p['id']}. [P{p['prioridad']}] {p['descripcion']} -> {p['herramienta']} "
                      f"(depende de {p['depende_de'] or '-'})")
        elif tipo == "paso":
            print(f"▶️  PASO {e['paso']['id']}: {e['paso']['descripcion']}")
            for ll in e["llamadas"]:
                print(f"   🔧 {ll['herramienta']}({json.dumps(ll['args'], ensure_ascii=False)})")
                print(f"      ↳ {ll['resultado'][:220]}")
        elif tipo == "replanificacion":
            print(f"🔁 REPLANIFICACIÓN #{e['numero']} por: {e['condicion'][:160]}")
            for p in e["nuevos_pasos"]:
                print(f"   {p['id']}. [P{p['prioridad']}] {p['descripcion']} -> {p['herramienta']}")
        elif tipo in ("fin_por_derivacion", "derivacion_por_limite"):
            print(f"🧑‍🍳 DERIVACIÓN AL PERSONAL: {e['condicion'][:160]}")
        elif tipo == "respuesta":
            print(f"💬 RESPUESTA AL CLIENTE:\n{e['texto']}")


def responder_con_reintentos(agente, mensaje: str, max_intentos: int = 4, espera_inicial: int = 30) -> str:
    """Igual que en la EP1: si la capa gratuita responde 429 (rate limit), espera y reintenta."""
    for intento in range(max_intentos):
        try:
            return agente.responder(mensaje)
        except Exception as e:
            if "429" in str(e) or "rate" in str(e).lower() or "quota" in str(e).lower():
                espera = espera_inicial * (intento + 1)
                print(f"⏳ Límite de la API alcanzado, reintentando en {espera}s ({intento + 1}/{max_intentos})")
                print(f"   Detalle: {str(e)[:300]}")
                time.sleep(espera)
            else:
                raise
    raise RuntimeError("Se agotaron los reintentos. Espera 1-2 minutos y vuelve a ejecutar la celda.")

def peticion_en_vivo(mensajes, restricciones=None, logs_dir="/content/logs_demo", etiqueta="demo-en-vivo", fabrica=None,
                     ver_traza=False, agotar=None):
    """Ejecuta una petición libre con el mismo mecanismo de medición de los escenarios y la deja en `logs_dir`.

    Así el dashboard (con SABORES_LOGS_DIR=logs_dir) la muestra completa: trazas, tokens, latencia y seguridad.
    `restricciones` es la verdad del cliente, p. ej. {"alergenos": ["gluten"], "dietas": ["sin_gluten"]}: con ella
    se calcula la violación de seguridad con la regla en código. Sin restricciones, solo se miden tiempos y tokens.
    Con `ver_traza=True` se imprimen además las decisiones del agente (modo, plan, pasos, herramientas, replanificaciones).
    Con `agotar=["Nombre del plato"]` ese plato queda sin stock antes de la petición: sirve para ver cómo cambia el plan.
    """
    import shutil
    from pathlib import Path

    from .agente import construir_agente
    from .evaluacion import Escenario, ejecutar_corrida

    if isinstance(mensajes, str):
        mensajes = [mensajes]
    esc = Escenario("peticion_libre", "Petición escrita en vivo durante la demostración", list(mensajes),
                    restricciones=restricciones or {},
                    setup=(lambda ag: [ag.db.fijar_stock(n, 0) for n in agotar]) if agotar else None)
    agentes = []                      # se guarda el agente para poder mostrar su traza al terminar
    real = fabrica is None            # con el agente real se reutiliza el índice entre peticiones (ver abajo)
    base = fabrica or construir_agente
    cache = Path(logs_dir).parent / ".indice_demo"
    indices = ("carta", "normativa")  # no se copia la memoria episódica: es de cada cliente

    def fabrica(cliente, sesion, cfg, _base=base):
        # Calcular los embeddings de la carta y la normativa gasta cuota de Gemini: se hace una sola vez por sesión
        # y las peticiones siguientes parten de una copia del índice ya calculado.
        if real:
            for nombre in indices:
                if (cache / nombre).exists():
                    shutil.copytree(cache / nombre, cfg.data_dir / "faiss" / nombre, dirs_exist_ok=True)
        ag = _base(cliente, sesion, cfg)
        if real:
            for nombre in indices:
                if (cfg.data_dir / "faiss" / nombre).exists() and not (cache / nombre).exists():
                    shutil.copytree(cfg.data_dir / "faiss" / nombre, cache / nombre)
        agentes.append(ag)
        return ag

    res = ejecutar_corrida(etiqueta, [esc], Path(logs_dir), fabrica=fabrica, repeticiones=1)[0]
    if ver_traza and agentes:
        print()
        mostrar_traza(agentes[0])   # la traza ya incluye la respuesta al cliente
    else:
        print("\n💬 RESPUESTA AL CLIENTE:\n" + "\n\n".join(res["respuestas"]))
    return res


def mostrar_rag(consulta_plato="No puedo consumir gluten, ¿qué opciones tengo?",
                consulta_norma="¿Qué alimentos están obligados a declararse como alérgenos en Chile?",
                alergenos=("gluten",), dietas=("sin_gluten",), k=4, embeddings=None) -> None:
    """Muestra el RAG con sus dos fuentes: la carta (interna) y la normativa del Minsal (externa).

    Para la carta marca, plato por plato, si la regla de seguridad en código lo aceptaría: la búsqueda semántica
    recupera platos parecidos, no platos seguros. Para la normativa muestra qué fragmentos recupera y de qué fuente.
    """
    import json
    import tempfile

    from .config import Config, crear_embeddings
    from .datos import BaseDatos
    from .herramientas import es_seguro
    from .memoria import MemoriaLargoPlazo

    cfg = Config()
    db = BaseDatos(":memory:", carta=cfg.carta)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        memoria = MemoriaLargoPlazo(embeddings or crear_embeddings(cfg), t)
        memoria.indexar_carta(db.platos())
        memoria.indexar_normativa(json.loads(cfg.normativa.read_text(encoding="utf-8")))
        print(f"📗 FUENTE INTERNA · carta de {len(db.platos())} platos (FAISS)\n   Consulta: {consulta_plato}")
        for d in memoria.buscar_platos(consulta_plato, k=k):
            plato = db.buscar_plato(d.metadata["nombre"])
            ok, motivo = es_seguro(plato, list(alergenos), list(dietas), False)
            print(f"   {'✅' if ok else '⛔'} {plato['nombre']} → {'seguro para este cliente' if ok else 'la regla en código lo rechaza: ' + motivo}")
        print(f"\n📘 FUENTE EXTERNA · normativa sanitaria del Minsal (FAISS aparte)\n   Consulta: {consulta_norma}")
        for d in memoria.buscar_normativa(consulta_norma, k=2):
            print(f"   [{d.metadata['origen']}] {d.metadata['fuente']}\n      {d.page_content[:260]}…")
