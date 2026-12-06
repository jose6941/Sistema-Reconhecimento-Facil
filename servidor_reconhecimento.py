"""
============================================================================
Sistema de Reconhecimento Facial de Baixo Custo - Servidor de Processamento
TCC - IFSP Câmpus Birigui
============================================================================

Recebe imagens do ESP32-CAM (stream MJPEG contínuo ou POST multipart),
executa o pipeline de visão computacional (pré-processamento, detecção facial
via Haar Cascade e reconhecimento via LBPH) e registra os acessos.

Disponibiliza também uma API REST e eventos em tempo real (SSE) para o
painel web em Next.js (Abas: Ao vivo, Pessoas, Histórico).

Principais correções desta versão:
  - Detecção facial IDÊNTICA no treino e no reconhecimento (mesma função).
  - Rejeição de rostos pequenos demais e de imagens tremidas (filtro de nitidez).
  - Votação temporal: a decisão exige VOTOS_MINIMOS frames concordantes.
  - Troca atômica do modelo LBPH (sem condição de corrida durante o retreino).
  - Fim das threads "fantasmas" ao reconectar a câmera (controle por geração).
  - Vídeo do painel na taxa da câmera (a inferência apenas sobrepõe a caixa).
  - IDs de pessoas estáveis (ids_pastas.json), sem renumerar ao cadastrar alguém.
  - Recortes salvos com margem, para que o retreino consiga reaproveitá-los.
"""

import os
import json
import time
import queue
import shutil
import logging
import argparse
import threading
from collections import deque, Counter
from datetime import datetime

import cv2
import numpy as np
import requests
from flask import Flask, request, jsonify, Response, send_from_directory
from flask_cors import CORS

import banco_dados

# --------------------------------------------------------------------------
# CONFIGURAÇÕES GERAIS E DIRETÓRIOS
# --------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATASET_DIR = os.path.join(BASE_DIR, "dataset")             # dataset/<nome_pessoa>/*.jpg
MODEL_PATH = os.path.join(BASE_DIR, "modelo_lbph.yml")
LABELS_PATH = os.path.join(BASE_DIR, "labels.json")          # {"0": "Fulano", "1": "Ciclano"}
IDS_PASTAS_PATH = os.path.join(BASE_DIR, "ids_pastas.json")  # {"fulano": 0, "ciclano": 1}

STATIC_DIR = os.path.join(BASE_DIR, "static")
DESCONHECIDOS_DIR = os.path.join(STATIC_DIR, "desconhecidos")
ACESSOS_DIR = os.path.join(STATIC_DIR, "acessos")

for _d in (DATASET_DIR, STATIC_DIR, DESCONHECIDOS_DIR, ACESSOS_DIR):
    os.makedirs(_d, exist_ok=True)

HAAR_CASCADE_PATH = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
CAMERA_ID = "CAM-01 · Portaria"

# --- Reconhecimento ---
# LBPH retorna uma DISTÂNCIA (quanto menor, mais parecido). Calibre com dados reais:
# registre as distâncias de pessoas cadastradas e não cadastradas e escolha o
# valor que melhor separa os dois grupos.
LBPH_CONFIDENCE_THRESHOLD = 65.0
FACE_SIZE = (200, 200)            # Tamanho do ROI normalizado (treino e reconhecimento)

# --- Detecção (usada igualmente no treino e no reconhecimento) ---
HAAR_SCALE_FACTOR = 1.1
HAAR_MIN_NEIGHBORS = 6
TAMANHO_MIN_BUSCA = 40            # Menor rosto que o Haar procura (px)
TAMANHO_MIN_FACE = 70             # Menor rosto aceito para reconhecer (px na imagem original)
APLICAR_MEDIANA = False           # Mediana apaga textura usada pelo LBPH; ative só se ainda houver riscos

# --- Qualidade ---
# Variância do Laplaciano no rosto. Abaixo disso = tremido/sem foco.
# Calibre observando o campo "nitidez" retornado/logado.
NITIDEZ_MINIMA = 40.0
MARGEM_RECORTE = 0.30             # Margem salva ao redor do rosto nas capturas (30% de cada lado)

# --- Treino ---
MINIMO_FOTOS_RECOMENDADO = 15
LARGURA_MAX_TREINO = 640          # Fotos maiores (ex.: celular) são reduzidas...
LARGURA_REF_TREINO = 400          # ...para ~400 px, aproximando a resolução CIF da câmera

# --- Decisão temporal (stream) ---
VOTOS_JANELA = 5                  # Últimos N frames com rosto válido
VOTOS_MINIMOS = 3                 # Mínimo de frames concordantes para decidir
FRAMES_SEM_FACE_RESET = 5         # Frames sem rosto que zeram a votação
DEBOUNCE_AUTORIZADO = 4.0         # s entre registros da mesma pessoa
DEBOUNCE_DESCONHECIDO = 10.0      # s entre registros de desconhecidos
VALIDADE_ANOTACAO = 0.6           # s que a caixa continua desenhada no vídeo

COR_VERDE = (0, 200, 0)
COR_VERMELHA = (0, 0, 255)
COR_AMARELA = (0, 200, 255)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("reconhecimento_facial")

app = Flask(__name__, static_folder="static", static_url_path="/static")
CORS(app)  # Permite requisições do frontend Next.js (porta 3000)

# --------------------------------------------------------------------------
# ESTADO GLOBAL E SSE
# --------------------------------------------------------------------------
eventos_clientes = []
ultimo_reconhecimento = {
    "status": "idle",
    "user": None,
    "user_id": None,
    "confidence": 0.0,
    "data_hora": None,
    "foto_url": None,
    "camera_id": CAMERA_ID,
}


def notificar_clientes_sse(evento: dict):
    """Envia um evento JSON para todos os navegadores conectados via SSE."""
    for q in list(eventos_clientes):
        try:
            q.put_nowait(evento)
        except Exception:
            pass


# --------------------------------------------------------------------------
# FUNÇÕES AUXILIARES (compartilhadas entre treino e reconhecimento)
# --------------------------------------------------------------------------
def nome_para_pasta(nome: str) -> str:
    pasta = (nome or "").strip().lower().replace(" ", "_")
    return "".join(c for c in pasta if c.isalnum() or c == "_")


def pasta_para_nome(pasta: str) -> str:
    return pasta.replace("_", " ").title()


def preprocessar(image_bgr):
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    if APLICAR_MEDIANA:
        gray = cv2.medianBlur(gray, 3)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    return clahe.apply(gray)


def detectar_face_principal(cascade, gray):
    """Retorna a maior face (x, y, w, h) ou None. Mesma função no treino e no reconhecimento."""
    faces = cascade.detectMultiScale(
        gray,
        scaleFactor=HAAR_SCALE_FACTOR,
        minNeighbors=HAAR_MIN_NEIGHBORS,
        minSize=(TAMANHO_MIN_BUSCA, TAMANHO_MIN_BUSCA),
    )
    if len(faces) == 0:
        return None
    x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
    return int(x), int(y), int(w), int(h)


def normalizar_face(gray, box):
    x, y, w, h = box
    roi = gray[y:y + h, x:x + w]
    interp = cv2.INTER_AREA if w > FACE_SIZE[0] else cv2.INTER_LINEAR
    return cv2.resize(roi, FACE_SIZE, interpolation=interp)


def medir_nitidez(gray_face):
    return float(cv2.Laplacian(gray_face, cv2.CV_64F).var())


def recorte_com_margem(img, box, margem=MARGEM_RECORTE):
    x, y, w, h = box
    mx, my = int(w * margem), int(h * margem)
    x0, y0 = max(0, x - mx), max(0, y - my)
    x1, y1 = min(img.shape[1], x + w + mx), min(img.shape[0], y + h + my)
    return img[y0:y1, x0:x1].copy()


def face_de_recorte_salvo(gray):
    """Fallback do treino: imagem já é um recorte com margem; remove a margem."""
    h, w = gray.shape[:2]
    fator = 1.0 + 2 * MARGEM_RECORTE
    fw, fh = int(w / fator), int(h / fator)
    return ((w - fw) // 2, (h - fh) // 2, fw, fh)


def ajustar_escala_treino(img):
    """Reduz fotos grandes (celular) para resolução próxima à da câmera."""
    h, w = img.shape[:2]
    if w > LARGURA_MAX_TREINO:
        escala = LARGURA_REF_TREINO / float(w)
        img = cv2.resize(img, (LARGURA_REF_TREINO, int(h * escala)), interpolation=cv2.INTER_AREA)
    return img


def desenhar_anotacao(img, box, cor, rotulo):
    x, y, w, h = box
    cv2.rectangle(img, (x, y), (x + w, y + h), cor, 2)
    cv2.putText(img, rotulo, (x, max(25, y - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, cor, 2)


# --- IDs estáveis por pasta (não renumera ao cadastrar alguém novo) ---
_ids_lock = threading.Lock()


def _carregar_ids_pastas():
    if os.path.exists(IDS_PASTAS_PATH):
        with open(IDS_PASTAS_PATH, "r", encoding="utf-8") as f:
            return {k: int(v) for k, v in json.load(f).items()}
    # Migração: preserva os IDs do labels.json antigo, se existir
    mapa = {}
    if os.path.exists(LABELS_PATH):
        try:
            with open(LABELS_PATH, "r", encoding="utf-8") as f:
                for k, v in json.load(f).items():
                    mapa[nome_para_pasta(v)] = int(k)
        except Exception as e:
            logger.warning("Não foi possível migrar labels.json: %s", e)
    return mapa


def obter_ou_criar_id(pasta: str) -> int:
    with _ids_lock:
        mapa = _carregar_ids_pastas()
        if pasta not in mapa:
            mapa[pasta] = max(mapa.values(), default=-1) + 1
            with open(IDS_PASTAS_PATH, "w", encoding="utf-8") as f:
                json.dump(mapa, f, ensure_ascii=False, indent=2)
        return mapa[pasta]


# --- Cache curto do status (ativo/revogado) para não consultar o banco a cada frame ---
_cache_status = {}


def status_usuario(uid):
    agora = time.monotonic()
    item = _cache_status.get(uid)
    if item and agora - item[1] < 3.0:
        return item[0]
    s = banco_dados.obter_status_usuario(uid)
    _cache_status[uid] = (s, agora)
    return s


# --------------------------------------------------------------------------
# PIPELINE DE VISÃO COMPUTACIONAL
# --------------------------------------------------------------------------
class FaceRecognitionPipeline:
    def __init__(self):
        self.face_cascade = cv2.CascadeClassifier(HAAR_CASCADE_PATH)
        self.cascade_lock = threading.Lock()
        self.model_lock = threading.Lock()
        self.recognizer = None
        self.labels = {}
        self._load_model()

    def _load_model(self):
        """Carrega em um objeto NOVO e troca de forma atômica (seguro durante a inferência)."""
        if not (os.path.exists(MODEL_PATH) and os.path.exists(LABELS_PATH)):
            logger.warning("Modelo treinado não encontrado. O sistema aguardará treinamento.")
            return
        try:
            novo = cv2.face.LBPHFaceRecognizer_create()
            novo.read(MODEL_PATH)
            with open(LABELS_PATH, "r", encoding="utf-8") as f:
                labels = {int(k): v for k, v in json.load(f).items()}
            with self.model_lock:
                self.recognizer = novo
                self.labels = labels
            logger.info("Modelo LBPH carregado (%d identidades).", len(labels))
        except Exception as e:
            logger.error("Erro ao carregar modelo LBPH: %s", e)

    @property
    def modelo_carregado(self):
        return self.recognizer is not None and bool(self.labels)

    def process_image(self, image_bytes):
        image_bgr = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
        if image_bgr is None:
            return {"status": "error", "message": "Imagem inválida ou corrompida."}
        return self.analisar_imagem(image_bgr)

    def analisar_imagem(self, image_bgr):
        gray = preprocessar(image_bgr)
        with self.cascade_lock:
            box = detectar_face_principal(self.face_cascade, gray)

        if box is None:
            return {"status": "no_face_detected", "image_bgr": image_bgr}

        x, y, w, h = box
        base = {
            "image_bgr": image_bgr,
            "box": box,
            "face_crop": recorte_com_margem(image_bgr, box),
        }

        if w < TAMANHO_MIN_FACE:
            return {**base, "status": "face_too_small", "message": "Aproxime-se da câmera."}

        nitidez = medir_nitidez(gray[y:y + h, x:x + w])
        base["nitidez"] = round(nitidez, 1)
        if nitidez < NITIDEZ_MINIMA:
            return {**base, "status": "low_quality", "message": "Imagem tremida ou sem foco."}

        face_roi = normalizar_face(gray, box)
        with self.model_lock:
            if self.recognizer is None or not self.labels:
                return {**base, "status": "error", "message": "Modelo não treinado."}
            label_id, distance = self.recognizer.predict(face_roi)
            user_name = self.labels.get(int(label_id), "desconhecido")

        distance = float(distance)
        if distance <= LBPH_CONFIDENCE_THRESHOLD:
            return {
                **base,
                "status": "authorized",
                "user": user_name,
                "user_id": int(label_id),
                "confidence": round(max(0.0, 1.0 - distance / 100.0), 2),
                "distance_lbph": round(distance, 2),
            }
        return {
            **base,
            "status": "denied",
            "user": None,
            "user_id": None,
            "confidence": 0.0,
            "distance_lbph": round(distance, 2),
        }


pipeline = FaceRecognitionPipeline()


# --------------------------------------------------------------------------
# REGISTRO DE EVENTOS (compartilhado entre stream e POST /reconhecer)
# --------------------------------------------------------------------------
def registrar_evento(status: str, resultado: dict) -> dict:
    """Salva o recorte, grava o log, atualiza o estado 'Ao vivo' e notifica via SSE."""
    global ultimo_reconhecimento

    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    foto_rel_path = None
    usuario_nome = resultado.get("user")
    crop = resultado.get("face_crop")
    tem_crop = crop is not None and getattr(crop, "size", 0) > 0

    if status == "denied":
        if tem_crop:
            filename = f"desconhecido_{timestamp_str}.jpg"
            cv2.imwrite(os.path.join(DESCONHECIDOS_DIR, filename), crop)
            foto_rel_path = f"/static/desconhecidos/{filename}"
            captura_id = banco_dados.salvar_captura_desconhecida(foto_rel_path)
            resultado["captura_id"] = captura_id
            usuario_nome = f"Desconhecido #{captura_id}"
        else:
            usuario_nome = "Desconhecido"
    elif status in ("authorized", "revoked") and tem_crop:
        filename = f"acesso_{timestamp_str}.jpg"
        cv2.imwrite(os.path.join(ACESSOS_DIR, filename), crop)
        foto_rel_path = f"/static/acessos/{filename}"

    agora_iso = datetime.now().isoformat(timespec="seconds")
    confianca = float(resultado.get("confidence", 0.0))
    distancia = resultado.get("distance_lbph")

    log_id = banco_dados.registrar_log(
        usuario_id=resultado.get("user_id"),
        usuario_nome=usuario_nome,
        status=status,
        confianca=confianca,
        distancia_lbph=distancia,
        foto_path=foto_rel_path,
    )

    ultimo_reconhecimento = {
        "status": status,
        "user": usuario_nome,
        "user_id": resultado.get("user_id"),
        "confidence": confianca,
        "distance_lbph": distancia,
        "data_hora": agora_iso,
        "foto_url": foto_rel_path,
        "camera_id": CAMERA_ID,
    }

    notificar_clientes_sse({
        "tipo": "novo_acesso",
        "dados": {
            "id": log_id,
            "data_hora": agora_iso,
            "usuario_nome": usuario_nome,
            "status": status,
            "confianca": confianca,
            "distancia_lbph": distancia,
            "foto_path": foto_rel_path,
        },
    })

    resultado.update({
        "status": status,
        "user": usuario_nome,
        "foto_path": foto_rel_path,
        "data_hora": agora_iso,
        "log_id": log_id,
    })
    return resultado


# --------------------------------------------------------------------------
# WORKER DO STREAM DO ESP32-CAM
# --------------------------------------------------------------------------
class ESP32StreamWorker:
    """
    - Thread de rede: lê o MJPEG do ESP32 e publica cada frame imediatamente para o
      painel (vídeo na taxa real da câmera), sobrepondo a última caixa detectada.
    - Thread de inferência: processa sempre o frame mais recente, atualiza a caixa,
      faz a votação temporal e registra os acessos.
    - Controle por "geração": threads de conexões antigas encerram sozinhas.
    """

    def __init__(self):
        self.running = False
        self.connected = False
        self.url = None
        self.geracao = 0
        self.resp_atual = None
        self.thread_network = None
        self.thread_infer = None

        self.fps = 0.0                 # frames recebidos da câmera por segundo
        self.fps_inferencia = 0.0      # frames analisados por segundo
        self.last_frame_ts = None

        self.frame_condition = threading.Condition()
        self.latest_raw_jpeg = None
        self.latest_stream_jpeg = None
        self.frame_id = 0
        self.new_frame_event = threading.Event()

        self.anotacao_lock = threading.Lock()
        self.anotacao = None           # {"box", "cor", "rotulo", "ts"}

        self.votos = deque(maxlen=VOTOS_JANELA)
        self.frames_sem_face = 0
        self.last_log_time = {}
        self.last_frame_saved_ts = 0.0
        self.frame_save_interval_seconds = 0.5

    # ---------------- controle ----------------
    def _ativo(self, g):
        return self.running and g == self.geracao

    def conectar(self, base_url: str):
        self.desconectar()
        base = base_url.strip().rstrip("/")
        if not base.startswith("http"):
            base = "http://" + base
        self.url = base if base.endswith(("/stream", "/capture")) else base + "/stream"

        self.geracao += 1
        g = self.geracao
        self.running = True
        self.connected = False
        self.votos.clear()
        self.frames_sem_face = 0

        self.thread_network = threading.Thread(target=self._loop_stream, args=(g,), daemon=True)
        self.thread_infer = threading.Thread(target=self._loop_inferencia, args=(g,), daemon=True)
        self.thread_network.start()
        self.thread_infer.start()
        logger.info("Worker de stream iniciado para: %s", self.url)

    def desconectar(self):
        self.running = False
        self.connected = False
        self.geracao += 1  # invalida threads antigas

        resp = self.resp_atual
        if resp is not None:
            try:
                resp.close()  # desbloqueia a leitura do socket
            except Exception:
                pass

        self.new_frame_event.set()
        with self.frame_condition:
            self.frame_condition.notify_all()

        atual = threading.current_thread()
        for t in (self.thread_network, self.thread_infer):
            if t and t.is_alive() and t is not atual:
                t.join(timeout=2.0)

        self.thread_network = None
        self.thread_infer = None
        self.url = None
        self.fps = 0.0
        self.fps_inferencia = 0.0
        with self.frame_condition:
            self.latest_raw_jpeg = None
            self.latest_stream_jpeg = None
        with self.anotacao_lock:
            self.anotacao = None
        logger.info("Worker de stream desconectado.")

    def obter_status(self):
        return {
            "conectado": self.running and self.connected
                         and bool(self.thread_network and self.thread_network.is_alive()),
            "url": self.url,
            "fps": self.fps,
            "fps_inferencia": self.fps_inferencia,
            "ultimo_frame_ts": self.last_frame_ts,
        }

    def obter_frame_stream(self):
        with self.frame_condition:
            return self.latest_stream_jpeg

    def obter_novo_frame(self, ultimo_id_visto: int, timeout: float = 0.5):
        """Retorna (novo_id, frame) apenas quando há frame novo, sem duplicar."""
        with self.frame_condition:
            if self.frame_id == ultimo_id_visto and self.running:
                self.frame_condition.wait(timeout=timeout)
            if self.frame_id != ultimo_id_visto and self.latest_stream_jpeg is not None:
                return self.frame_id, self.latest_stream_jpeg
            return ultimo_id_visto, None

    @staticmethod
    def _obter_candidatos_url(base_url: str):
        """Testa a URL informada e a alternativa na porta 81 (padrão do CameraWebServer)."""
        import urllib.parse
        p = urllib.parse.urlsplit(base_url)
        candidatos = [base_url]
        if ":" not in p.netloc:
            candidatos.append(urllib.parse.urlunsplit((p.scheme, f"{p.netloc}:81", p.path, p.query, p.fragment)))
        elif p.netloc.endswith(":81"):
            candidatos.append(urllib.parse.urlunsplit((p.scheme, p.netloc[:-3], p.path, p.query, p.fragment)))
        return candidatos

    # ---------------- thread de rede ----------------
    def _loop_stream(self, g):
        frames_count = 0
        fps_start = time.time()
        falhas = 0

        while self._ativo(g):
            resp, url_ativa = None, None
            for u in self._obter_candidatos_url(self.url):
                if not self._ativo(g):
                    break
                try:
                    logger.info("Conectando ao stream do ESP32 em %s ...", u)
                    r = requests.get(u, stream=True, timeout=(3, 5))
                    if r.status_code == 200:
                        resp, url_ativa = r, u
                        break
                    r.close()
                except requests.RequestException:
                    pass

            if resp is None:
                if not self._ativo(g):
                    break
                falhas += 1
                self.connected = False
                if falhas % 5 == 1:
                    logger.warning("Falha ao conectar no stream (%s). Verifique IP/alimentação.", self.url)
                time.sleep(2)
                continue

            if not self._ativo(g):
                resp.close()
                break

            self.resp_atual = resp
            self.url = url_ativa
            self.connected = True
            falhas = 0
            logger.info("Conectado ao stream do ESP32: %s", self.url)

            buffer = bytearray()
            try:
                for chunk in resp.iter_content(chunk_size=16384):
                    if not self._ativo(g):
                        break
                    if not chunk:
                        continue
                    buffer.extend(chunk)

                    ultimo_jpeg = None
                    while True:
                        inicio = buffer.find(b"\xff\xd8")
                        if inicio < 0:
                            del buffer[:-1]  # mantém 1 byte (pode ser metade do marcador)
                            break
                        if inicio > 0:
                            del buffer[:inicio]
                        fim = buffer.find(b"\xff\xd9", 2)
                        if fim < 0:
                            break
                        ultimo_jpeg = bytes(buffer[:fim + 2])
                        del buffer[:fim + 2]

                    if ultimo_jpeg:
                        self._novo_frame_recebido(ultimo_jpeg)
                        frames_count += 1
                        agora = time.time()
                        if agora - fps_start >= 1.0:
                            self.fps = round(frames_count / (agora - fps_start), 1)
                            frames_count = 0
                            fps_start = agora

                    if len(buffer) > 1_000_000:
                        buffer.clear()
            except Exception as e:
                if self._ativo(g):
                    falhas += 1
                    if falhas % 10 == 1:
                        logger.warning("Instabilidade no stream do ESP32 (%s): %s", self.url, e)
                    time.sleep(1.0)
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
                if self.resp_atual is resp:
                    self.resp_atual = None
                if g == self.geracao:
                    self.connected = False

    def _novo_frame_recebido(self, jpeg: bytes):
        with self.frame_condition:
            self.latest_raw_jpeg = jpeg
        self.new_frame_event.set()

        saida = self._anotar_jpeg(jpeg)
        with self.frame_condition:
            self.latest_stream_jpeg = saida
            self.frame_id += 1
            self.frame_condition.notify_all()

    def _anotar_jpeg(self, jpeg: bytes) -> bytes:
        """Sem rosto recente: repassa o JPEG original (sem re-encode)."""
        with self.anotacao_lock:
            anot = self.anotacao
        if anot is None or time.monotonic() - anot["ts"] > VALIDADE_ANOTACAO:
            return jpeg
        img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return jpeg
        desenhar_anotacao(img, anot["box"], anot["cor"], anot["rotulo"])
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        return buf.tobytes() if ok else jpeg

    # ---------------- thread de inferência ----------------
    def _loop_inferencia(self, g):
        frames = 0
        t0 = time.time()
        while self._ativo(g):
            try:
                if not self.new_frame_event.wait(timeout=0.2):
                    continue
                self.new_frame_event.clear()
                if not self._ativo(g):
                    break
                with self.frame_condition:
                    frame_bytes = self.latest_raw_jpeg
                if not frame_bytes:
                    continue

                self._processar_frame(frame_bytes)

                frames += 1
                agora = time.time()
                if agora - t0 >= 1.0:
                    self.fps_inferencia = round(frames / (agora - t0), 1)
                    frames = 0
                    t0 = agora
            except Exception as e:
                logger.error("Erro na inferência do frame: %s", e, exc_info=True)
                time.sleep(0.05)

    def _processar_frame(self, jpg_bytes: bytes):
        self.last_frame_ts = datetime.now().isoformat(timespec="seconds")
        resultado = pipeline.process_image(jpg_bytes)
        status = resultado.get("status")
        img = resultado.get("image_bgr")

        if status == "no_face_detected":
            with self.anotacao_lock:
                self.anotacao = None
            self.frames_sem_face += 1
            if self.frames_sem_face >= FRAMES_SEM_FACE_RESET:
                self.votos.clear()
            if img is not None:
                self._salvar_ultimo_frame(img)
            return

        if "box" not in resultado:  # imagem corrompida
            return
        self.frames_sem_face = 0

        # ----- anotação visual do frame -----
        if status == "authorized":
            if status_usuario(resultado["user_id"]) == "revogado":
                cor, rotulo = COR_VERMELHA, f"{resultado['user']} (revogado)"
            else:
                cor, rotulo = COR_VERDE, f"{resultado['user']} ({resultado['confidence'] * 100:.0f}%)"
        elif status == "denied":
            cor, rotulo = COR_VERMELHA, "Desconhecido"
        elif status == "face_too_small":
            cor, rotulo = COR_AMARELA, "Aproxime-se"
        elif status == "low_quality":
            cor, rotulo = COR_AMARELA, "Imagem tremida"
        else:
            cor, rotulo = COR_AMARELA, resultado.get("message", "Aguarde")

        with self.anotacao_lock:
            self.anotacao = {"box": resultado["box"], "cor": cor, "rotulo": rotulo, "ts": time.monotonic()}

        if img is not None:
            frame_box = img.copy()
            desenhar_anotacao(frame_box, resultado["box"], cor, rotulo)
            self._salvar_ultimo_frame(frame_box)

        if status not in ("authorized", "denied"):
            return  # rosto pequeno/tremido/modelo ausente: não vota

        # ----- votação temporal -----
        voto = resultado["user_id"] if status == "authorized" else -1
        enxuto = {k: resultado[k] for k in
                  ("user", "user_id", "confidence", "distance_lbph", "face_crop", "nitidez")
                  if k in resultado}
        self.votos.append((voto, enxuto))

        vencedor, qtd = Counter(v for v, _ in self.votos).most_common(1)[0]
        if qtd < VOTOS_MINIMOS:
            return

        votos_vencedor = [r for v, r in self.votos if v == vencedor]
        self.votos.clear()

        melhor = dict(min(votos_vencedor, key=lambda r: r.get("distance_lbph", 999.0)))
        dist_media = float(np.mean([r.get("distance_lbph", 0.0) for r in votos_vencedor]))
        melhor["distance_lbph"] = round(dist_media, 2)

        if vencedor >= 0:
            status_final = "authorized"
            melhor["confidence"] = round(max(0.0, 1.0 - dist_media / 100.0), 2)
            if status_usuario(vencedor) == "revogado":
                status_final = "revoked"
                melhor["mensagem"] = "Acesso negado: Usuário com permissão revogada!"
        else:
            status_final = "denied"
            melhor["confidence"] = 0.0

        # ----- debounce -----
        chave = f"user_{vencedor}" if vencedor >= 0 else "desconhecido"
        intervalo = DEBOUNCE_AUTORIZADO if vencedor >= 0 else DEBOUNCE_DESCONHECIDO
        agora = time.monotonic()
        if agora - self.last_log_time.get(chave, float("-inf")) < intervalo:
            return
        self.last_log_time[chave] = agora

        registrar_evento(status_final, melhor)
        logger.info("[Stream] %s -> %s (dist. média %.1f, %d votos)",
                    melhor.get("user"), status_final, dist_media, qtd)

    def _salvar_ultimo_frame(self, frame):
        agora = time.monotonic()
        if agora - self.last_frame_saved_ts < self.frame_save_interval_seconds:
            return
        if cv2.imwrite(os.path.join(STATIC_DIR, "ultimo_frame.jpg"), frame):
            self.last_frame_saved_ts = agora


stream_worker = ESP32StreamWorker()


# --------------------------------------------------------------------------
# ROTAS DE RECONHECIMENTO (POST DO ESP32-CAM)
# --------------------------------------------------------------------------
@app.route("/reconhecer", methods=["POST"])
def reconhecer():
    """
    Recebe uma imagem via POST multipart/form-data (campo 'imagem').
    Neste modo não há votação temporal (é um único frame).
    Só registra no histórico decisões reais (authorized/revoked/denied).
    """
    if "imagem" not in request.files:
        return jsonify({"status": "error", "message": "Campo 'imagem' ausente."}), 400

    image_bytes = request.files["imagem"].read()
    if not image_bytes:
        return jsonify({"status": "error", "message": "Arquivo de imagem vazio."}), 400

    resultado = pipeline.process_image(image_bytes)
    status = resultado.get("status")

    if status == "authorized" and status_usuario(resultado.get("user_id")) == "revogado":
        status = "revoked"
        resultado["status"] = "revoked"
        resultado["mensagem"] = "Acesso negado: Usuário com permissão revogada!"

    img = resultado.get("image_bgr")
    if img is not None:
        frame_box = img.copy()
        if "box" in resultado:
            cor = COR_VERDE if status == "authorized" else (
                COR_VERMELHA if status in ("denied", "revoked") else COR_AMARELA)
            rotulo = f"{resultado.get('user') or 'Desconhecido'} ({resultado.get('confidence', 0) * 100:.0f}%)"
            desenhar_anotacao(frame_box, resultado["box"], cor, rotulo)
        cv2.imwrite(os.path.join(STATIC_DIR, "ultimo_frame.jpg"), frame_box)

    if status in ("authorized", "revoked", "denied"):
        registrar_evento(status, resultado)

    logger.info("Reconhecimento (POST): %s -> %s", resultado.get("user"), resultado.get("status"))
    resposta = {k: v for k, v in resultado.items() if k not in ("image_bgr", "face_crop", "box")}
    return jsonify(resposta), 200


@app.route("/saude", methods=["GET"])
def saude():
    return jsonify({"status": "ok", "modelo_carregado": pipeline.modelo_carregado}), 200


# --------------------------------------------------------------------------
# API REST PARA O FRONTEND NEXT.JS
# --------------------------------------------------------------------------
def _int_arg(nome, padrao):
    try:
        return int(request.args.get(nome, padrao))
    except (TypeError, ValueError):
        return padrao


@app.route("/api/status", methods=["GET"])
def api_status():
    return jsonify({
        "status": "online",
        "modelo_carregado": pipeline.modelo_carregado,
        "total_identidades": len(pipeline.labels),
        "limiar_lbph": LBPH_CONFIDENCE_THRESHOLD,
        "camera_id": CAMERA_ID,
        "ultimo_reconhecimento": ultimo_reconhecimento,
    }), 200


@app.route("/api/eventos", methods=["GET"])
def api_eventos():
    """Server-Sent Events: notificações em tempo real para o Next.js."""
    def gerador():
        q = queue.Queue(maxsize=30)
        eventos_clientes.append(q)
        try:
            yield f"data: {json.dumps({'tipo': 'init', 'dados': ultimo_reconhecimento})}\n\n"
            while True:
                try:
                    evento = q.get(timeout=25)
                    yield f"data: {json.dumps(evento)}\n\n"
                except queue.Empty:
                    yield ": ping\n\n"
        except GeneratorExit:
            pass
        finally:
            if q in eventos_clientes:
                eventos_clientes.remove(q)

    return Response(gerador(), mimetype="text/event-stream")


@app.route("/api/logs", methods=["GET"])
def api_logs():
    logs = banco_dados.consultar_logs(
        usuario_nome=request.args.get("usuario"),
        status=request.args.get("status"),
        data_inicio=request.args.get("data_inicio"),
        data_fim=request.args.get("data_fim"),
        limite=_int_arg("limite", 100),
    )
    return jsonify(logs), 200


@app.route("/api/logs/recentes", methods=["GET"])
def api_logs_recentes():
    return jsonify(banco_dados.consultar_logs(limite=_int_arg("limite", 15))), 200


@app.route("/api/logs/excecoes", methods=["GET"])
def api_logs_excecoes():
    return jsonify(banco_dados.listar_excecoes(limite=_int_arg("limite", 15))), 200


@app.route("/api/usuarios", methods=["GET"])
def api_usuarios():
    usuarios = banco_dados.listar_usuarios()
    for u in usuarios:
        pasta = os.path.join(DATASET_DIR, nome_para_pasta(u["nome"]))
        if os.path.isdir(pasta):
            u["total_fotos"] = len([f for f in os.listdir(pasta)
                                    if f.lower().endswith((".jpg", ".jpeg", ".png"))])
        else:
            u["total_fotos"] = 0
    return jsonify(usuarios), 200


@app.route("/api/usuarios/<int:usuario_id>/status", methods=["PATCH"])
def api_atualizar_status_usuario(usuario_id: int):
    dados = request.get_json(silent=True) or {}
    novo_status = dados.get("status")
    if novo_status not in ("ativo", "revogado"):
        return jsonify({"erro": "Status inválido. Use 'ativo' ou 'revogado'."}), 400
    try:
        banco_dados.atualizar_status_usuario(usuario_id, novo_status)
        _cache_status.pop(usuario_id, None)  # vale imediatamente
        return jsonify({"sucesso": True, "usuario_id": usuario_id, "novo_status": novo_status}), 200
    except Exception as e:
        return jsonify({"erro": str(e)}), 500


@app.route("/api/capturas-desconhecidas", methods=["GET"])
def api_capturas_desconhecidas():
    return jsonify(banco_dados.listar_capturas_desconhecidas(apenas_pendentes=True)), 200


@app.route("/api/vincular-captura", methods=["POST"])
def api_vincular_captura():
    """Vincula uma captura sem cadastro a uma pessoa e dispara o retreino."""
    dados = request.get_json(silent=True) or {}
    nome_pessoa = (dados.get("nome_pessoa") or "").strip()
    try:
        captura_id = int(dados.get("captura_id"))
    except (TypeError, ValueError):
        captura_id = None

    if captura_id is None or not nome_pessoa:
        return jsonify({"erro": "Campos 'captura_id' e 'nome_pessoa' são obrigatórios."}), 400

    pasta = nome_para_pasta(nome_pessoa)
    if not pasta:
        return jsonify({"erro": "Nome de pessoa inválido."}), 400

    capturas = banco_dados.listar_capturas_desconhecidas(apenas_pendentes=False, limite=500)
    captura = next((c for c in capturas if c["id"] == captura_id), None)
    if not captura:
        return jsonify({"erro": "Captura não encontrada."}), 404

    pasta_destino = os.path.join(DATASET_DIR, pasta)
    os.makedirs(pasta_destino, exist_ok=True)

    caminho_origem = os.path.join(BASE_DIR, captura["caminho_foto"].lstrip("/").replace("/", os.sep))
    foto_copiada = False
    if os.path.isfile(caminho_origem):
        novo_arquivo = f"vinculado_{captura_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
        shutil.copy2(caminho_origem, os.path.join(pasta_destino, novo_arquivo))
        foto_copiada = True
    else:
        logger.warning("Arquivo da captura #%d não encontrado: %s", captura_id, caminho_origem)

    usuario_id = obter_ou_criar_id(pasta)  # ID real e estável (antes era sempre 0)
    banco_dados.resolver_captura_desconhecida(captura_id, usuario_id=usuario_id)

    threading.Thread(target=treinar_modelo, daemon=True).start()

    msg = f"Captura #{captura_id} vinculada a '{nome_pessoa}'. Retreinamento iniciado!"
    if not foto_copiada:
        msg += " (Aviso: arquivo da foto não encontrado; nada foi adicionado ao dataset.)"
    return jsonify({"sucesso": True, "foto_copiada": foto_copiada, "mensagem": msg}), 200


@app.route("/api/treinar", methods=["POST"])
def api_treinar():
    if _treino_lock.locked():
        return jsonify({"sucesso": False, "mensagem": "Já existe um treinamento em andamento."}), 409
    threading.Thread(target=treinar_modelo, daemon=True).start()
    return jsonify({"sucesso": True, "mensagem": "Treinamento do modelo LBPH iniciado."}), 200


@app.route("/api/estatisticas", methods=["GET"])
def api_estatisticas():
    return jsonify(banco_dados.obter_estatisticas_historico()), 200


@app.route("/api/camera/ultimo-frame", methods=["GET"])
def api_ultimo_frame():
    if os.path.isfile(os.path.join(STATIC_DIR, "ultimo_frame.jpg")):
        return send_from_directory(STATIC_DIR, "ultimo_frame.jpg")
    if os.path.isfile(os.path.join(STATIC_DIR, "placeholder.jpg")):
        return send_from_directory(STATIC_DIR, "placeholder.jpg")
    return "", 204


@app.route("/api/camera/stream", methods=["GET"])
def api_camera_stream():
    """MJPEG (multipart/x-mixed-replace) na taxa real da câmera, cada frame uma única vez."""
    def gerar():
        ultimo_id = 0
        while True:
            novo_id, frame_bytes = stream_worker.obter_novo_frame(ultimo_id)
            if frame_bytes and novo_id != ultimo_id:
                ultimo_id = novo_id
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: " + str(len(frame_bytes)).encode("ascii") + b"\r\n\r\n"
                    + frame_bytes + b"\r\n"
                )
            elif not stream_worker.running or not stream_worker.connected:
                time.sleep(0.1)

    response = Response(gerar(), mimetype="multipart/x-mixed-replace; boundary=frame")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.route("/api/simular-leitura", methods=["POST"])
def api_simular_leitura():
    """Simula uma tentativa de acesso (demonstração para a banca sem a câmera)."""
    global ultimo_reconhecimento
    dados = request.get_json(silent=True) or {}
    tipo = dados.get("tipo", "autorizado")
    nome = dados.get("nome", "Marina Costa")
    agora = datetime.now().isoformat(timespec="seconds")

    if tipo == "autorizado":
        confianca, distancia, status = 0.96, 38.4, "authorized"
        usuario_nome, usuario_id = nome, 1
    elif tipo == "revogado":
        confianca, distancia, status = 0.94, 42.1, "revoked"
        usuario_nome = nome if nome != "Marina Costa" else "Sérgio Baptista"
        usuario_id = 2
    else:
        confianca, distancia, status = 0.0, 88.7, "denied"
        captura_id = banco_dados.salvar_captura_desconhecida("/static/desconhecidos/simulacao.jpg")
        usuario_nome, usuario_id = f"Desconhecido #{captura_id}", None

    log_id = banco_dados.registrar_log(
        usuario_id=usuario_id, usuario_nome=usuario_nome, status=status,
        confianca=confianca, distancia_lbph=distancia,
    )

    ultimo_reconhecimento = {
        "status": status, "user": usuario_nome, "user_id": usuario_id,
        "confidence": confianca, "distance_lbph": distancia, "data_hora": agora,
        "foto_url": None, "camera_id": CAMERA_ID,
    }
    notificar_clientes_sse({
        "tipo": "novo_acesso",
        "dados": {
            "id": log_id, "data_hora": agora, "usuario_nome": usuario_nome,
            "status": status, "confianca": confianca, "distancia_lbph": distancia,
            "foto_path": None,
        },
    })
    return jsonify({"sucesso": True, "simulacao": ultimo_reconhecimento}), 200


# --------------------------------------------------------------------------
# TREINAMENTO DO MODELO (./dataset/<nome_pessoa>/*.jpg)
# --------------------------------------------------------------------------
_treino_lock = threading.Lock()


def treinar_modelo():
    """Impede dois treinamentos simultâneos."""
    if not _treino_lock.acquire(blocking=False):
        logger.warning("Treinamento já em andamento; pedido ignorado.")
        return False
    try:
        return _treinar_modelo_interno()
    except Exception as e:
        logger.error("Erro no treinamento: %s", e, exc_info=True)
        return False
    finally:
        _treino_lock.release()


def _treinar_modelo_interno():
    if not os.path.isdir(DATASET_DIR):
        logger.error("Diretório de dataset não encontrado: %s", DATASET_DIR)
        return False

    cascade = cv2.CascadeClassifier(HAAR_CASCADE_PATH)  # instância própria (thread-safe)
    recognizer = cv2.face.LBPHFaceRecognizer_create()

    pastas = sorted(d for d in os.listdir(DATASET_DIR) if os.path.isdir(os.path.join(DATASET_DIR, d)))
    if not pastas:
        logger.warning("Nenhuma pasta de usuário encontrada em %s", DATASET_DIR)
        return False

    faces_treino, ids_treino, labels, resumo = [], [], {}, []

    for pasta in pastas:
        pessoa_dir = os.path.join(DATASET_DIR, pasta)
        pid = obter_ou_criar_id(pasta)
        nome = pasta_para_nome(pasta)
        arquivos = [f for f in os.listdir(pessoa_dir) if f.lower().endswith((".jpg", ".jpeg", ".png"))]
        aproveitadas = 0

        for arquivo in arquivos:
            img = cv2.imread(os.path.join(pessoa_dir, arquivo))
            if img is None:
                continue
            img = ajustar_escala_treino(img)
            gray = preprocessar(img)
            box = detectar_face_principal(cascade, gray)
            e_recorte = max(gray.shape[:2]) <= 300  # provável recorte salvo pelo próprio sistema

            if box is None:
                if not e_recorte:
                    continue
                box = face_de_recorte_salvo(gray)
            elif box[2] < TAMANHO_MIN_FACE * 0.8 and not e_recorte:
                continue  # rosto pequeno demais em foto inteira

            faces_treino.append(normalizar_face(gray, box))
            ids_treino.append(pid)
            aproveitadas += 1

        if aproveitadas > 0:
            labels[pid] = nome
        resumo.append((nome, len(arquivos), aproveitadas))

    if not faces_treino:
        logger.warning("Nenhuma face válida encontrada no dataset para treinamento.")
        return False

    recognizer.train(faces_treino, np.array(ids_treino, dtype=np.int32))

    # Grava em arquivos temporários e substitui (nunca deixa modelo pela metade em disco)
    tmp_modelo = os.path.join(BASE_DIR, "modelo_lbph.tmp.yml")
    tmp_labels = os.path.join(BASE_DIR, "labels.tmp.json")
    recognizer.write(tmp_modelo)
    with open(tmp_labels, "w", encoding="utf-8") as f:
        json.dump({str(k): v for k, v in labels.items()}, f, ensure_ascii=False, indent=2)
    os.replace(tmp_modelo, MODEL_PATH)
    os.replace(tmp_labels, LABELS_PATH)

    banco_dados.salvar_usuarios(labels)
    pipeline._load_model()

    logger.info("--- Treinamento concluído ---")
    for nome, total, aprov in resumo:
        aviso = "  <-- poucas fotos!" if aprov < MINIMO_FOTOS_RECOMENDADO else ""
        logger.info("  %-25s %3d/%3d fotos aproveitadas%s", nome, aprov, total, aviso)

    notificar_clientes_sse({
        "tipo": "treinamento_concluido",
        "dados": {"total_identidades": len(labels), "total_amostras": len(faces_treino)},
    })
    return True


# --------------------------------------------------------------------------
# CONTROLE DA CÂMERA
# --------------------------------------------------------------------------
@app.route("/api/camera/conectar", methods=["POST"])
def api_camera_conectar():
    dados = request.get_json(silent=True) or {}
    url = dados.get("url")
    if not url:
        return jsonify({"erro": "Campo 'url' é obrigatório (ex: http://192.168.0.55)."}), 400
    stream_worker.conectar(url)
    return jsonify({"sucesso": True, "status": stream_worker.obter_status()}), 200


@app.route("/api/camera/desconectar", methods=["POST"])
def api_camera_desconectar():
    stream_worker.desconectar()
    return jsonify({"sucesso": True, "status": stream_worker.obter_status()}), 200


@app.route("/api/camera/info", methods=["GET"])
def api_camera_info():
    return jsonify(stream_worker.obter_status()), 200


# --------------------------------------------------------------------------
# INICIALIZAÇÃO
# --------------------------------------------------------------------------
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Servidor de reconhecimento facial")
    parser.add_argument("--train", action="store_true", help="Treina o modelo LBPH a partir do dataset")
    parser.add_argument("--serve", action="store_true", help="Sobe o servidor Flask")
    parser.add_argument("--esp32-url", default=None, help="Conecta ao stream do ESP32-CAM (ex: http://192.168.0.55)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", default=5000, type=int)
    args = parser.parse_args()

    banco_dados.inicializar_banco()

    if args.train:
        treinar_modelo()
    else:
        if args.esp32_url:
            logger.info("Conectando automaticamente ao ESP32-CAM em %s ...", args.esp32_url)
            stream_worker.conectar(args.esp32_url)
        logger.info("Servidor Flask em http://%s:%d ...", args.host, args.port)
        app.run(host=args.host, port=args.port, debug=False, threaded=True)
