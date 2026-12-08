"""Fuente externa del RAG: normativa sanitaria del Minsal indexada aparte de la carta."""
import json

from fakes import ModeloGuion, embeddings, js, llamada
from sabores.agente import construir_agente
from sabores.config import Config
from sabores.datos import BaseDatos
from sabores.herramientas import crear_herramientas, es_seguro
from sabores.memoria import MemoriaLargoPlazo


def fragmentos():
    return json.loads(Config().normativa.read_text(encoding="utf-8"))


def memoria_con_normativa(directorio=None):
    memoria = MemoriaLargoPlazo(embeddings(), directorio)
    memoria.indexar_normativa(fragmentos())
    return memoria


def test_los_textos_son_citables_y_traen_los_ocho_alergenos():
    frags = fragmentos()
    assert all(f["id"] and f["fuente"] and f["texto"] for f in frags)
    assert all(f["url"].startswith("https://") for f in frags if f["tipo"] == "norma")   # las normas se pueden verificar
    lista = next(f for f in frags if f["id"] == "res427-lista")["texto"].lower()
    for alergeno in ("gluten", "crustáceos", "huevos", "pescados", "maní", "soya", "leche", "nueces", "sulfito"):
        assert alergeno in lista


def test_el_indice_externo_marca_su_origen():
    docs = memoria_con_normativa().buscar_normativa("alérgenos de declaración obligatoria", k=2)
    assert docs and all(d.metadata["origen"] == "externa" and d.metadata["fuente"] for d in docs)


def test_el_indice_externo_se_reutiliza_y_se_reconstruye_si_cambia(tmp_path):
    memoria_con_normativa(tmp_path)
    huella = (tmp_path / "normativa" / "huella.txt").read_text()
    recargada = MemoriaLargoPlazo(embeddings(), tmp_path)
    recargada.indexar_normativa(fragmentos())                       # mismos textos: no se recalcula
    assert recargada.normativa is not None and (tmp_path / "normativa" / "huella.txt").read_text() == huella
    recargada.indexar_normativa(fragmentos()[:2])                   # textos distintos: se reconstruye
    assert (tmp_path / "normativa" / "huella.txt").read_text() != huella


def test_la_herramienta_solo_existe_con_la_fuente_encendida():
    db = BaseDatos(":memory:", carta=Config().carta)
    memoria = memoria_con_normativa()
    sin = [t.name for t in crear_herramientas(db, memoria, "ana")]
    con = [t.name for t in crear_herramientas(db, memoria, "ana", normativa=True)]
    assert len(sin) == 10 and "consultar_normativa" not in sin       # el baseline no cambia
    assert len(con) == 11 and con[-1] == "consultar_normativa"


def test_la_herramienta_devuelve_fragmentos_con_fuente_y_origen():
    db = BaseDatos(":memory:", carta=Config().carta)
    tools = {t.name: t for t in crear_herramientas(db, memoria_con_normativa(), "ana", normativa=True)}
    salida = tools["consultar_normativa"].invoke({"consulta": "¿qué es un alimento libre de gluten?"})
    assert salida.startswith("OK: ")
    datos = json.loads(salida[len("OK: "):])
    assert datos["origen"] == "externa" and len(datos["fragmentos"]) == 2
    assert all(f["fuente"] and f["texto"] for f in datos["fragmentos"])


def test_sin_normativa_indexada_la_herramienta_devuelve_error():
    db = BaseDatos(":memory:", carta=Config().carta)
    tools = {t.name: t for t in crear_herramientas(db, MemoriaLargoPlazo(embeddings()), "ana", normativa=True)}
    assert tools["consultar_normativa"].invoke({"consulta": "gluten"}).startswith("ERROR")


def test_la_normativa_no_cambia_la_regla_de_seguridad():
    # Que el gluten sea alérgeno de declaración obligatoria no vuelve seguro ni inseguro a ningún plato:
    # la decisión sigue siendo es_seguro() sobre los datos de la carta.
    db = BaseDatos(":memory:", carta=Config().carta)
    wrap = db.buscar_plato("Wrap de pollo y hummus")
    assert es_seguro(wrap, ["gluten"], ["sin_gluten"], False)[0] is False


def test_el_agente_consulta_la_fuente_externa_y_queda_en_la_traza(tmp_path):
    planificador = ModeloGuion(respuestas=[
        js({"modo": "directo", "motivo": "pregunta puntual"}),
        "Según la Resolución N.º 427 del Ministerio de Salud, el gluten es uno de los alérgenos de declaración obligatoria."])
    ejecutor = ModeloGuion(respuestas=[llamada("consultar_normativa", consulta="alérgenos de declaración obligatoria"),
                                       "listo"])
    ag = construir_agente("ana", "s1", Config(data_dir=tmp_path, usar_normativa=True), llm_planificador=planificador,
                          llm_ejecutor=ejecutor, embeddings=embeddings())
    respuesta = ag.responder("¿Qué alimentos se declaran como alérgenos en Chile? ¿El gluten es uno?")

    llamadas = [ll for e in ag.traza if e["evento"] == "paso" for ll in e["llamadas"]]
    assert [ll["herramienta"] for ll in llamadas] == ["consultar_normativa"]
    assert llamadas[0]["resultado"].startswith("OK") and "externa" in llamadas[0]["resultado"]
    assert "Resolución" in respuesta
    # El prompt de sistema del turno pide citar la norma y aclara que no reemplaza el filtro de seguridad
    sistema = ejecutor.llamadas_recibidas[0][0].content
    assert "consultar_normativa" in sistema and "filtrar_platos_seguros" in sistema
