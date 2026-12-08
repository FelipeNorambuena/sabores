"""La petición en vivo deja logs que el dashboard puede abrir, en una carpeta aparte de las corridas del informe."""
import json

import pytest
from fakes import ModeloGuion, embeddings, js
from sabores.agente import construir_agente
from sabores.demo import peticion_en_vivo
from sabores.observabilidad import metricas as m


def _fabrica(cliente, sesion, cfg):
    planificador = ModeloGuion(respuestas=[js({"modo": "directo", "motivo": "consulta puntual"}),
                                           "Te recomiendo el Bowl de quinoa y garbanzos."])
    return construir_agente(cliente, sesion, cfg, llm_planificador=planificador,
                            llm_ejecutor=ModeloGuion(respuestas=["ok"]), embeddings=embeddings())


def test_peticion_en_vivo_escribe_trazas_y_resultados_etiquetados(tmp_path):
    res = peticion_en_vivo("Soy celíaca, ¿qué me recomiendas?", {"alergenos": ["gluten"], "dietas": ["sin_gluten"]},
                           logs_dir=tmp_path, fabrica=_fabrica)
    assert res["etiqueta"] == "demo-en-vivo" and res["error"] is None
    spans, resultados = m.cargar(tmp_path)
    assert set(resultados["etiqueta"]) == {"demo-en-vivo"}
    assert (spans["tipo"] == "turno").sum() == 1
    assert len(json.loads((tmp_path / "resultados.jsonl").read_text(encoding="utf-8").splitlines()[0])["respuestas"]) == 1


def test_dashboard_abre_la_carpeta_demo(tmp_path, monkeypatch):
    pytest.importorskip("streamlit.testing.v1")
    from pathlib import Path

    from streamlit.testing.v1 import AppTest
    peticion_en_vivo("Hola", logs_dir=tmp_path, fabrica=_fabrica)
    monkeypatch.setenv("SABORES_LOGS_DIR", str(tmp_path))
    at = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "dashboard" / "app.py"), default_timeout=120).run()
    assert not at.exception
    assert at.sidebar.text_input[0].value == str(tmp_path)


def test_peticion_en_vivo_con_traza_imprime_las_decisiones(tmp_path, capsys):
    peticion_en_vivo("Hola", logs_dir=tmp_path, fabrica=_fabrica, ver_traza=True)
    salida = capsys.readouterr().out
    assert "MODO: directo" in salida and "RESPUESTA AL CLIENTE" in salida
    assert salida.count("RESPUESTA AL CLIENTE") == 1          # la respuesta no se imprime dos veces


def test_mostrar_rag_separa_fuente_interna_y_externa(capsys):
    from sabores.demo import mostrar_rag
    mostrar_rag(embeddings=embeddings())
    salida = capsys.readouterr().out
    assert "FUENTE INTERNA" in salida and "FUENTE EXTERNA" in salida
    assert "[externa]" in salida and "Resolución Exenta N.º 427" in salida
    assert "rechaza" in salida                                   # algún plato recuperado tiene gluten: la regla lo marca


def test_el_indice_se_calcula_una_sola_vez_por_sesion(tmp_path, monkeypatch):
    """Cada petición real calcularía los embeddings de la carta (cuota de Gemini): la segunda reutiliza el índice."""
    from langchain_core.embeddings import Embeddings

    import sabores.agente as modulo_agente

    class Contador(Embeddings):
        def __init__(self):
            self.base, self.documentos = embeddings(), 0

        def embed_documents(self, textos):
            self.documentos += len(textos)
            return self.base.embed_documents(textos)

        def embed_query(self, texto):
            return self.base.embed_query(texto)

    contador, original = Contador(), modulo_agente.construir_agente

    def con_modelo_simulado(cliente, sesion, cfg):
        planificador = ModeloGuion(respuestas=[js({"modo": "directo", "motivo": "puntual"}), "Hola"])
        return original(cliente, sesion, cfg, llm_planificador=planificador, llm_ejecutor=ModeloGuion(respuestas=["ok"]),
                        embeddings=contador)

    monkeypatch.setattr(modulo_agente, "construir_agente", con_modelo_simulado)
    logs = tmp_path / "logs_demo"
    peticion_en_vivo("Hola", logs_dir=logs)
    primera = contador.documentos
    assert primera >= 30 and (tmp_path / ".indice_demo" / "carta" / "huella.txt").exists()
    peticion_en_vivo("Hola otra vez", logs_dir=logs)
    assert contador.documentos == primera                          # no se volvió a gastar cuota en embeddings
    assert not (tmp_path / ".indice_demo" / "episodica").exists()  # la memoria de cada cliente no se comparte
