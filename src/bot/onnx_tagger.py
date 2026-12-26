import csv
import logging
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import requests
from PIL import Image
from tqdm import tqdm

logger = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_MODEL_DIR = os.environ.get("ONNX_MODEL_DIR", os.path.join(_PROJECT_ROOT, "models"))
_MODEL_PATH = os.path.join(_MODEL_DIR, "pixai-tagger-v1.0-int8.onnx")
_TAGS_PATH = os.path.join(_MODEL_DIR, "pixai-tagger-v1.0-selected_tags.csv")

_HF_FILE_MODEL = "model_int8.onnx"
_HF_FILE_TAGS = "selected_tags.csv"
_HF_SOURCES = [
    "https://hf-mirror.com/Mexes/pixai-tagger-v1.0-onnx-fp32-fp16-int8/resolve/main",
    "https://huggingface.co/Mexes/pixai-tagger-v1.0-onnx-fp32-fp16-int8/resolve/main",
]

_DOWNLOAD_THREADS = 8
_DOWNLOAD_TIMEOUT = (10, 30)
_SOURCE_DEADLINE = 15

_PAD_COLOR = (0, 0, 0)
_TARGET_SIZE = 1008

_CATEGORY_ID_MAP = {
    0: "general",
    1: "style",
    3: "copyright",
    4: "character",
    5: "meta",
    9: "rating",
}

_THRESHOLDS = {
    "general": 0.17,
    "style": 0.15,
    "copyright": 0.24,
    "character": 0.27,
    "meta": 0.17,
    "rating": 0.41,
    "default": 0.5,
}

CATEGORY_MAP = {
    "general": "一般",
    "character": "角色",
    "copyright": "版权",
    "style": "画师",
    "meta": "元信息",
    "rating": "元信息",
}


def _download_chunk(url: str, start: int, end: int, dest_path: str) -> None:
    """Download a byte range directly into the target file."""
    headers = {"Range": f"bytes={start}-{end}"}
    resp = requests.get(url, headers=headers, stream=True, timeout=60)
    resp.raise_for_status()
    with open(dest_path, "r+b") as f:
        f.seek(start)
        for chunk in resp.iter_content(chunk_size=1024 * 1024):
            if chunk:
                f.write(chunk)


def _do_head(url: str):
    """HEAD request in a dedicated thread so we can enforce a hard deadline."""
    return requests.head(url, timeout=_DOWNLOAD_TIMEOUT, allow_redirects=True)


def _download_file(file_name: str, dest: str) -> None:
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    name = os.path.basename(dest)
    tmp_dest = f"{dest}.part"

    for base_url in _HF_SOURCES:
        url = f"{base_url}/{file_name}"
        logger.info("尝试从 %s 下载...", base_url)
        try:
            with ThreadPoolExecutor(max_workers=1) as ex:
                future = ex.submit(_do_head, url)
                head = future.result(timeout=_SOURCE_DEADLINE)
            head.raise_for_status()
            total = int(head.headers.get("content-length") or head.headers.get("x-linked-size") or 0)
            supports_range = head.headers.get("accept-ranges") == "bytes" and total > 0

            logger.info("连接成功，文件大小: %.1f MB", total / 1048576 if total else 0)
            if supports_range and total > 50 * 1024 * 1024:
                _parallel_download(url, tmp_dest, total, name)
            else:
                _sequential_download(url, tmp_dest, total, name)
            os.replace(tmp_dest, dest)
            return
        except TimeoutError:
            logger.warning("%s: HEAD 请求 %d 秒超时，切下一个源", base_url, _SOURCE_DEADLINE)
        except requests.RequestException as e:
            logger.warning("%s: %s，切下一个源", base_url, e)
        finally:
            if os.path.exists(tmp_dest):
                try:
                    os.remove(tmp_dest)
                except OSError:
                    pass
    raise RuntimeError(f"下载失败 {name}: 所有源均不可用")


def _parallel_download(url: str, dest: str, total: int, name: str) -> None:
    chunk_size = (total + _DOWNLOAD_THREADS - 1) // _DOWNLOAD_THREADS
    ranges = []
    for i in range(_DOWNLOAD_THREADS):
        start = i * chunk_size
        end = min(start + chunk_size, total) - 1
        if start < total:
            ranges.append((start, end))

    with open(dest, "wb") as f:
        f.truncate(total)

    downloaded = 0
    last_pct = -1
    with tqdm(total=total, unit="B", unit_scale=True, desc=name, file=sys.stderr, position=0, leave=True, mininterval=1) as pbar:
        with ThreadPoolExecutor(max_workers=_DOWNLOAD_THREADS) as executor:
            futures = {
                executor.submit(_download_chunk, url, s, e, dest): (s, e)
                for s, e in ranges
            }
            for future in as_completed(futures):
                s, e = futures[future]
                future.result()
                pbar.update(e - s + 1)
                downloaded += e - s + 1
                pct = downloaded * 100 // total
                if pct // 10 > last_pct // 10:
                    logger.info("下载进度 %s: %d%% (%.1f/%.1f MB)", name, pct, downloaded / 1048576, total / 1048576)
                    last_pct = pct


def _sequential_download(url: str, dest: str, total: int, name: str) -> None:
    resp = requests.get(url, stream=True, timeout=120)
    resp.raise_for_status()
    downloaded = 0
    last_pct = -1
    with open(dest, "wb") as f:
        with tqdm(total=total, unit="B", unit_scale=True, desc=name, file=sys.stderr, position=0, leave=True, mininterval=1) as pbar:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    pbar.update(len(chunk))
                    downloaded += len(chunk)
                    if total:
                        pct = downloaded * 100 // total
                        if pct // 10 > last_pct // 10:
                            logger.info("下载进度 %s: %d%% (%.1f/%.1f MB)", name, pct, downloaded / 1048576, total / 1048576)
                            last_pct = pct


def _ensure_model_files() -> None:
    os.makedirs(_MODEL_DIR, exist_ok=True)
    if not os.path.exists(_MODEL_PATH):
        logger.info("模型文件不存在，开始下载 (约 523MB)...")
        _download_file(_HF_FILE_MODEL, _MODEL_PATH)
        logger.info("模型下载完成: %s", _MODEL_PATH)
    if not os.path.exists(_TAGS_PATH):
        logger.info("标签文件不存在，开始下载...")
        _download_file(_HF_FILE_TAGS, _TAGS_PATH)
        logger.info("标签文件下载完成: %s", _TAGS_PATH)


def preprocess_image_pil(pil_image: Image.Image) -> np.ndarray:
    if pil_image.mode != "RGB":
        pil_image = pil_image.convert("RGB")

    scale = _TARGET_SIZE / max(pil_image.size)
    new_w = round(pil_image.width * scale)
    new_h = round(pil_image.height * scale)
    pil_image = pil_image.resize((new_w, new_h), Image.Resampling.BICUBIC)

    canvas = Image.new("RGB", (_TARGET_SIZE, _TARGET_SIZE), _PAD_COLOR)
    paste_x = (_TARGET_SIZE - new_w) // 2
    paste_y = (_TARGET_SIZE - new_h) // 2
    canvas.paste(pil_image, (paste_x, paste_y))

    arr = (np.asarray(canvas, dtype=np.float32) / 255.0 - 0.5) / 0.5
    arr = arr.transpose(2, 0, 1)[None]
    return np.ascontiguousarray(arr, dtype=np.float32)


class ONNXTagger:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._loaded = False
                    cls._instance._session = None
                    cls._instance._tags = None
                    cls._instance._input_name = None
                    cls._instance._output_name = None
        return cls._instance

    def _load(self):
        if self._loaded:
            return

        with self._lock:
            if self._loaded:
                return

            import onnxruntime as ort

            _ensure_model_files()

            logger.info("Loading ONNX model (pixai-tagger-v1.0 INT8)...")
            self._session = ort.InferenceSession(
                _MODEL_PATH,
                providers=["CPUExecutionProvider"],
            )

            with open(_TAGS_PATH, "r", encoding="utf-8") as f:
                self._tags = [
                    (row["name"], _CATEGORY_ID_MAP.get(int(row["category"]), "general"))
                    for row in csv.DictReader(f)
                ]

            self._input_name = self._session.get_inputs()[0].name
            self._output_name = self._session.get_outputs()[0].name
            self._loaded = True
            logger.info("ONNX model loaded (%d tags)", len(self._tags))

    def tag(self, pil_image: Image.Image) -> dict:
        self._load()

        input_tensor = preprocess_image_pil(pil_image)
        probs = self._session.run([self._output_name], {self._input_name: input_tensor})[0][0]

        raw_tags = {}
        for (tag_name, raw_cat), prob_val in zip(self._tags, probs):
            prob = float(prob_val)
            threshold = _THRESHOLDS.get(raw_cat, _THRESHOLDS["default"])
            if prob < threshold:
                continue
            raw_tags.setdefault(raw_cat, []).append((tag_name, prob))

        for cat in raw_tags:
            raw_tags[cat].sort(key=lambda x: x[1], reverse=True)
            raw_tags[cat] = raw_tags[cat][:30]

        display_tags = {}
        for cat_name, display_name in CATEGORY_MAP.items():
            if cat_name in raw_tags and raw_tags[cat_name]:
                display_tags.setdefault(display_name, []).extend(raw_tags[cat_name])

        for cat in display_tags:
            display_tags[cat].sort(key=lambda x: x[1], reverse=True)

        return display_tags
