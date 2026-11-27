"""Клиент LLM без SDK-зависимостей (urllib): Gemini, OpenAI-совместимые, Anthropic, Ollama.

* JSON-режим ответа, устойчивый разбор JSON;
* повторы с экспоненциальной задержкой при 429/5xx (бесплатный тариф Gemini);
* троттлинг запросов (RPM) и дисковый кэш — повторный прогон не тратит квоту.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MODELS = {
    "gemini": "gemini-3-flash-preview",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-sonnet-5-5",
    "ollama": "qwen2.5:7b",
}
GEMINI_FALLBACKS = ["gemini-3-flash-preview", "gemini-3.5-flash", "gemini-flash-latest",
                    "gemini-3.1-flash-lite", "gemini-flash-lite-latest"]


class LLMError(RuntimeError):
    pass


@dataclass
class LLMStats:
    calls: int = 0
    cached: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    retries: int = 0
    seconds: float = 0.0
    log: list = field(default_factory=list)


def load_env(path: str | Path = ".env") -> None:
    """Мини-загрузчик .env (без python-dotenv). Переменные окружения имеют приоритет."""
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def extract_json(text: str):
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    for open_c, close_c in (("{", "}"), ("[", "]")):
        a, b = t.find(open_c), t.rfind(close_c)
        if a >= 0 and b > a:
            chunk = t[a : b + 1]
            try:
                return json.loads(chunk)
            except json.JSONDecodeError:
                # частая ошибка моделей — висячие запятые
                chunk2 = re.sub(r",\s*([}\]])", r"\1", chunk)
                try:
                    return json.loads(chunk2)
                except json.JSONDecodeError:
                    continue
    raise LLMError("Модель вернула невалидный JSON")


class LLMClient:
    def __init__(self, provider: str | None = None, model: str | None = None,
                 temperature: float = 0.1, rpm: float | None = None,
                 cache_dir: str | Path | None = ".cache", verbose: bool = True):
        self.provider = (provider or os.getenv("LLM_PROVIDER") or self._detect()).lower()
        env_model = {
            "gemini": "GEMINI_MODEL", "openai": "OPENAI_MODEL",
            "anthropic": "ANTHROPIC_MODEL", "ollama": "OLLAMA_MODEL",
        }.get(self.provider, "")
        self.model = model or os.getenv(env_model) or DEFAULT_MODELS.get(self.provider, "")
        self.temperature = temperature
        default_rpm = 8 if self.provider == "gemini" else 30
        self.min_interval = 60.0 / float(rpm or os.getenv("LLM_RPM") or default_rpm)
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.verbose = verbose
        self.stats = LLMStats()
        self._last = 0.0
        self._tried: set = set()
        self._check_key()

    # ------------------------------------------------------------------ setup
    @staticmethod
    def _detect() -> str:
        for prov, var in (("gemini", "GEMINI_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY"),
                          ("openai", "OPENAI_API_KEY"), ("ollama", "OLLAMA_BASE_URL")):
            val = os.getenv(var, "")
            if val and "your_" not in val:
                return prov
        return "gemini"

    def _check_key(self):
        var = {"gemini": "GEMINI_API_KEY", "openai": "OPENAI_API_KEY",
               "anthropic": "ANTHROPIC_API_KEY"}.get(self.provider)
        if var:
            key = os.getenv(var, "")
            if not key or "your_" in key:
                raise LLMError(
                    f"Не найден {var}. Скопируйте .env.example в .env и вставьте ключ "
                    f"(или запустите с --offline для проверки без LLM)."
                )

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"

    # ------------------------------------------------------------------ public
    def complete_json(self, system: str, user: str, tag: str = "", max_tokens: int = 16384):
        key = hashlib.sha256(
            json.dumps([self.provider, self.model, self.temperature, system, user]).encode()
        ).hexdigest()[:32]
        cpath = self.cache_dir / f"{key}.json" if self.cache_dir else None
        if cpath and cpath.exists():
            self.stats.cached += 1
            self._say(f"  ↺ {tag}: из кэша")
            return json.loads(cpath.read_text(encoding="utf-8"))

        last_err: Exception | None = None
        for attempt in range(3):  # повтор при невалидном JSON
            text = self._call_with_retries(system, user, max_tokens, tag)
            try:
                data = extract_json(text)
                break
            except LLMError as exc:
                last_err = exc
                self._say(f"  ! {tag}: невалидный JSON, повтор {attempt + 1}")
                user = user + "\n\nВАЖНО: верни строго валидный JSON без пояснений и без markdown."
        else:
            raise LLMError(f"{tag}: {last_err}")
        if cpath:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            cpath.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return data

    # ------------------------------------------------------------------ internals
    def _say(self, msg: str):
        if self.verbose:
            print(msg, flush=True)

    def _throttle(self):
        wait = self.min_interval - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def _call_with_retries(self, system, user, max_tokens, tag) -> str:
        delay = 5.0
        for attempt in range(7):
            self._throttle()
            t0 = time.time()
            try:
                text = self._dispatch(system, user, max_tokens)
                dt = time.time() - t0
                self.stats.calls += 1
                self.stats.seconds += dt
                self.stats.log.append({"tag": tag, "seconds": round(dt, 1)})
                self._say(f"  ✓ {tag}: {dt:.1f} c")
                return text
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "ignore")[:400]
                if exc.code == 404 and self.provider == "gemini":
                    nxt = next((m for m in GEMINI_FALLBACKS if m != self.model and m not in self._tried), None)
                    self._tried.add(self.model)
                    if nxt:
                        self._say(f"  ! модель {self.model} недоступна, переключаюсь на {nxt}")
                        self.model = nxt
                        continue
                if exc.code == 503 and self.provider == "gemini" and attempt >= 1:
                    # модель перегружена — переходим на следующую из списка
                    self._tried.add(self.model)
                    nxt = next((m for m in GEMINI_FALLBACKS if m not in self._tried), None)
                    if nxt:
                        self._say(f"  ! {self.model} перегружена (503), переключаюсь на {nxt}")
                        self.model = nxt
                        continue
                if exc.code in (408, 429, 500, 502, 503, 504):
                    ra = exc.headers.get("Retry-After") if exc.headers else None
                    m = re.search(r'"retryDelay":\s*"(\d+)', body)
                    wait = float(ra) if ra and ra.isdigit() else (float(m.group(1)) + 1 if m else delay)
                    self.stats.retries += 1
                    self._say(f"  … {tag}: HTTP {exc.code}, жду {wait:.0f} c")
                    time.sleep(wait + random.random())
                    delay = min(delay * 2, 90)
                    continue
                raise LLMError(f"HTTP {exc.code}: {body}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                self.stats.retries += 1
                self._say(f"  … {tag}: сеть ({exc}), повтор через {delay:.0f} c")
                time.sleep(delay)
                delay = min(delay * 2, 90)
        raise LLMError(f"{tag}: исчерпаны повторы обращения к LLM")

    def _post(self, url: str, payload: dict, headers: dict) -> dict:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **headers}, method="POST")
        with urllib.request.urlopen(req, timeout=300) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _dispatch(self, system: str, user: str, max_tokens: int) -> str:
        p = self.provider
        if p == "gemini":
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
            payload = {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {
                    "temperature": self.temperature,
                    "responseMimeType": "application/json",
                    "maxOutputTokens": max(max_tokens, 32768),
                },
            }
            data = self._post(url, payload, {"x-goog-api-key": os.environ["GEMINI_API_KEY"]})
            um = data.get("usageMetadata", {})
            self.stats.prompt_tokens += um.get("promptTokenCount", 0)
            self.stats.output_tokens += um.get("candidatesTokenCount", 0)
            cands = data.get("candidates") or []
            if not cands:
                raise LLMError(f"Пустой ответ Gemini: {str(data)[:300]}")
            parts = cands[0].get("content", {}).get("parts", [])
            return "".join(pt.get("text", "") for pt in parts if not pt.get("thought"))
        if p in ("openai", "ollama"):
            if p == "openai":
                base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
                headers = {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"}
            else:
                base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/") + "/v1"
                headers = {}
            payload = {
                "model": self.model, "temperature": self.temperature, "max_tokens": max_tokens,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            }
            data = self._post(base.rstrip("/") + "/chat/completions", payload, headers)
            u = data.get("usage", {})
            self.stats.prompt_tokens += u.get("prompt_tokens", 0)
            self.stats.output_tokens += u.get("completion_tokens", 0)
            return data["choices"][0]["message"]["content"]
        if p == "anthropic":
            payload = {
                "model": self.model, "max_tokens": max_tokens, "temperature": self.temperature,
                "system": system, "messages": [{"role": "user", "content": user}],
            }
            data = self._post("https://api.anthropic.com/v1/messages", payload, {
                "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"})
            u = data.get("usage", {})
            self.stats.prompt_tokens += u.get("input_tokens", 0)
            self.stats.output_tokens += u.get("output_tokens", 0)
            return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        raise LLMError(f"Неизвестный провайдер: {p}")
