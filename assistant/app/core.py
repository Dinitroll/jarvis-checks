"""Jarvis's own Home Assistant settings, editable from the app: voice (ElevenLabs options),
character and model (the conversation agent's subentry), speech recognition (Assist pipeline)
and the voice satellite's controls.

Integration settings go through Home Assistant's own config flows (options flow and subentry
reconfigure flow) over the REST API, exactly as the HA UI does, so HA validates every value.
"""

import datetime
import json
import logging
import os
import urllib.error
import urllib.request

log = logging.getLogger("core")

REST = os.environ.get("HA_REST", "http://supervisor/core/api")

# Russian names for the fields the flows return (HA's REST API carries no translations).
LABELS = {
    # ElevenLabs
    "model": "Модель озвучки", "voice": "Голос", "stt_model": "Модель распознавания",
    "stt_auto_language": "Определять язык сам", "configure_voice": "Тонкая настройка голоса",
    "stability": "Стабильность", "similarity": "Похожесть на оригинал", "style": "Выразительность",
    "use_speaker_boost": "Усиление голоса", "speed": "Темп речи",
    "apply_text_normalization": "Нормализация текста",
    # Claude
    "prompt": "Инструкции (характер)", "llm_hass_api": "Доступ к дому", "recommended": "Рекомендованные настройки",
    "chat_model": "Модель Claude", "prompt_caching": "Кэширование", "max_tokens": "Длина ответа (токены)",
    "temperature": "Температура (фантазия)", "thinking_budget": "Бюджет размышлений",
    "thinking_effort": "Глубина размышлений", "web_search": "Поиск в интернете",
    "web_search_max_uses": "Поисков за ответ", "user_location": "Учитывать местоположение",
    "code_execution": "Выполнение кода", "web_fetch": "Чтение страниц",
}
HINTS = {
    "speed": "1 — обычно, меньше — медленнее, больше — быстрее",
    "stability": "выше — ровнее, ниже — живее и непредсказуемее",
    "style": "0 — спокойно, выше — эмоциональнее (и медленнее синтез)",
    "temperature": "0 — строго и предсказуемо, 1 — свободнее",
    "model": "Flash — быстрее всех; v3 — живее, но с задержкой",
    "configure_voice": "откроет второй шаг: темп, стабильность, выразительность",
    "recommended": "выключите, чтобы выбрать модель и тонкие настройки",
}


class Core:
    def __init__(self, ha, on_voice_change=None):
        self.ha = ha
        self.flows = {}  # flow_id -> kind
        self.on_voice_change = on_voice_change

    # ------------------------------------------------------------------ REST
    def rest(self, method, path, body=None, timeout=60):
        token = getattr(self.ha, "token", "") or os.environ.get("SUPERVISOR_TOKEN", "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(REST + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            raise RuntimeError(f"HA {exc.code}: {detail}") from exc
        return json.loads(raw) if raw else {}

    # ------------------------------------------------------------- lookups
    def pipeline(self):
        res = self.ha.request({"type": "assist_pipeline/pipeline/list"})
        pid = res.get("preferred_pipeline")
        pipes = res.get("pipelines", [])
        return next((p for p in pipes if p.get("id") == pid), pipes[0] if pipes else None)

    def entries(self, domain):
        return self.ha.request({"type": "config_entries/get", "domain": domain})

    def voice_entry(self):
        pipe = self.pipeline() or {}
        tts = pipe.get("tts_engine") or ""
        if tts.startswith("tts."):
            reg = self.ha.request({"type": "config/entity_registry/get", "entity_id": tts})
            if reg.get("config_entry_id"):
                return reg["config_entry_id"]
        found = self.entries("elevenlabs")
        return found[0]["entry_id"] if found else None

    def brain_target(self):
        """(entry_id, subentry_type, subentry_id) of the conversation agent the pipeline uses."""
        pipe = self.pipeline() or {}
        agent = pipe.get("conversation_engine") or ""
        if agent.startswith("conversation."):
            reg = self.ha.request({"type": "config/entity_registry/get", "entity_id": agent})
            if reg.get("config_entry_id") and reg.get("config_subentry_id"):
                return reg["config_entry_id"], "conversation", reg["config_subentry_id"]
        raise RuntimeError(f"не нашёл настройки агента {agent or '(нет)'}")

    def satellites(self):
        """Controls of the voice satellites (select / number / switch) that are online."""
        reg = self.ha.request({"type": "config/entity_registry/list"})
        devices = {e["device_id"] for e in reg if e["entity_id"].startswith("assist_satellite.") and e.get("device_id")}
        sts = {s["entity_id"]: s for s in self.ha.request({"type": "get_states"})}
        names = self.device_names(devices)
        out = []
        for e in reg:
            eid = e["entity_id"]
            if e.get("device_id") not in devices or e.get("disabled_by") or e.get("entity_category") == "diagnostic":
                continue
            domain = eid.split(".")[0]
            st = sts.get(eid)
            if domain not in ("select", "number", "switch") or not st or st["state"] in ("unavailable", "unknown"):
                continue
            a = st["attributes"]
            out.append({"entity_id": eid, "domain": domain, "name": a.get("friendly_name") or eid, "state": st["state"],
                        "device_id": e.get("device_id"), "device_name": names.get(e.get("device_id"), ""),
                        "options": a.get("options"), "min": a.get("min"), "max": a.get("max"), "step": a.get("step"),
                        "unit": a.get("unit_of_measurement")})
        out.sort(key=lambda x: ({"select": 0, "number": 1, "switch": 2}[x["domain"]], x["name"]))
        return out

    def device_names(self, ids):
        out = {}
        for d in self.ha.request({"type": "config/device_registry/list"}):
            if d["id"] in ids:
                out[d["id"]] = d.get("name_by_user") or d.get("name") or d["id"]
        return out

    def devices(self):
        """Voice satellites: [{device_id, name, satellite, online}] in name order."""
        reg = self.ha.request({"type": "config/entity_registry/list"})
        sats = {e["device_id"]: e["entity_id"] for e in reg
                if e["entity_id"].startswith("assist_satellite.") and e.get("device_id") and not e.get("disabled_by")}
        names = self.device_names(set(sats))
        sts = {s["entity_id"]: s["state"] for s in self.ha.request({"type": "get_states"})}
        out = [{"device_id": d, "name": names.get(d, d), "satellite": sat,
                "online": sts.get(sat) not in (None, "unavailable", "unknown")} for d, sat in sats.items()]
        return sorted(out, key=lambda x: x["name"])

    # ------------------------------------------------------------- overview
    def overview(self):
        pipe = self.pipeline() or {}
        stt = self.ha.request({"type": "stt/engine/list", "language": (pipe.get("language") or "ru")}).get("providers", [])
        sts = {s["entity_id"]: s["attributes"].get("friendly_name") for s in self.ha.request({"type": "get_states"})}
        return {
            "pipeline": {"id": pipe.get("id"), "name": pipe.get("name"), "stt_engine": pipe.get("stt_engine"),
                         "stt_language": pipe.get("stt_language"), "tts_voice": pipe.get("tts_voice"),
                         "conversation_engine": pipe.get("conversation_engine")},
            "stt": [{"id": p["engine_id"], "name": sts.get(p["engine_id"]) or p["engine_id"],
                     "languages": p.get("supported_languages", [])} for p in stt],
            "satellites": self.satellites(),
            "devices": self.devices(),
        }

    def set_stt(self, engine):
        pipe = self.pipeline()
        if not pipe:
            raise RuntimeError("нет пайплайна")
        lang_base = (pipe.get("language") or "ru").split("-")[0]
        providers = self.ha.request({"type": "stt/engine/list", "language": pipe.get("language") or "ru"}).get("providers", [])
        prov = next((p for p in providers if p["engine_id"] == engine), None)
        if not prov:
            raise RuntimeError("этот движок не знает языка пайплайна")
        langs = prov.get("supported_languages") or []
        lang = next((x for x in langs if x.split("-")[0] == lang_base), langs[0] if langs else lang_base)
        keys = ("conversation_engine", "conversation_language", "language", "name", "stt_engine", "stt_language",
                "tts_engine", "tts_language", "tts_voice", "wake_word_entity", "wake_word_id", "prefer_local_intents")
        payload = {k: pipe.get(k) for k in keys if k in pipe}
        payload.update({"stt_engine": engine, "stt_language": lang})
        self.ha.request({"type": "assist_pipeline/pipeline/update", "pipeline_id": pipe["id"], **payload})
        return {"stt_engine": engine, "stt_language": lang}

    def _lang_for(self, kind, engine, base):
        """Best language code an stt/tts engine offers for the pipeline language."""
        provs = self.ha.request({"type": f"{kind}/engine/list", "language": base}).get("providers", [])
        prov = next((p for p in provs if p["engine_id"] == engine), None)
        if not prov:
            raise RuntimeError(f"{engine} не говорит на языке пайплайна")
        langs = prov.get("supported_languages") or []
        b = base.split("-")[0]
        return next((x for x in langs if x.split("-")[0] == b), langs[0] if langs else base)

    def set_engines(self, stt=None, tts=None, voice=None):
        """Switch the pipeline's speech recognition and/or speech synthesis, keeping everything else."""
        pipe = self.pipeline()
        if not pipe:
            raise RuntimeError("нет пайплайна")
        base = pipe.get("language") or "ru"
        keys = ("conversation_engine", "conversation_language", "language", "name", "stt_engine", "stt_language",
                "tts_engine", "tts_language", "tts_voice", "wake_word_entity", "wake_word_id", "prefer_local_intents")
        payload = {k: pipe.get(k) for k in keys if k in pipe}
        if stt:
            payload.update({"stt_engine": stt, "stt_language": self._lang_for("stt", stt, base)})
        if tts:
            payload.update({"tts_engine": tts, "tts_language": self._lang_for("tts", tts, base), "tts_voice": voice})
        self.ha.request({"type": "assist_pipeline/pipeline/update", "pipeline_id": pipe["id"], **payload})
        return {k: payload[k] for k in ("stt_engine", "tts_engine", "tts_voice")}

    def pipeline_errors(self, since):
        """Errors of voice runs that started after `since` (epoch seconds): [(ts, code, message)]."""
        pipe = self.pipeline() or {}
        runs = self.ha.request({"type": "assist_pipeline/pipeline_debug/list", "pipeline_id": pipe.get("id")}).get("pipeline_runs", [])
        out = []
        for run in runs[-10:]:
            ts = datetime.datetime.fromisoformat(run["timestamp"]).timestamp()
            if ts <= since:
                continue
            ev = self.ha.request({"type": "assist_pipeline/pipeline_debug/get", "pipeline_id": pipe.get("id"),
                                  "pipeline_run_id": run["pipeline_run_id"]}).get("events", [])
            for e in ev:
                if e.get("type") == "error":
                    d = e.get("data") or {}
                    out.append((ts, d.get("code") or "", d.get("message") or ""))
        return out

    def tts_ok(self, engine, text="Да."):
        """True if the engine can synthesize a tiny phrase right now (bypasses the cache)."""
        pipe = self.pipeline() or {}
        body = {"engine_id": engine, "message": text, "language": self._lang_for("tts", engine, pipe.get("language") or "ru"),
                "cache": False}
        try:
            url = self.rest("POST", "/tts_get_url", body)["path"]
            token = getattr(self.ha, "token", "") or os.environ.get("SUPERVISOR_TOKEN", "")
            req = urllib.request.Request(REST.removesuffix("/api") + url, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
                return len(resp.read()) > 300
        except Exception as exc:  # pylint: disable=broad-except
            log.info("tts check %s: %s", engine, exc)
            return False

    def set_entity(self, entity_id, value):
        domain = entity_id.split(".")[0]
        if domain == "select":
            self.ha.call_service("select", "select_option", {"option": value}, {"entity_id": entity_id})
        elif domain == "number":
            self.ha.call_service("number", "set_value", {"value": float(value)}, {"entity_id": entity_id})
        elif domain == "switch":
            self.ha.call_service("switch", "turn_on" if value in (True, "on", "true", 1) else "turn_off", None,
                                 {"entity_id": entity_id})
        else:
            raise RuntimeError("этим не управляю")
        return {"ok": True}

    # ---------------------------------------------------------------- flows
    def _shape(self, kind, step):
        typ = step.get("type")
        if typ == "form":
            self.flows[step["flow_id"]] = kind
            fields = []
            for f in step.get("data_schema") or []:
                name = f.get("name")
                cur = (f.get("description") or {}).get("suggested_value", f.get("default"))
                fields.append({"name": name, "label": LABELS.get(name, name), "hint": HINTS.get(name, ""),
                               "required": bool(f.get("required")), "selector": f.get("selector"),
                               "type": f.get("type"), "value": cur, "default": f.get("default")})
            return {"type": "form", "flow_id": step["flow_id"], "step_id": step.get("step_id"),
                    "fields": fields, "errors": step.get("errors") or {}}
        if typ in ("create_entry", "abort"):
            self.flows.pop(step.get("flow_id"), None)
            ok = typ == "create_entry" or step.get("reason") in ("reconfigure_successful",)
            return {"type": "done" if ok else "abort", "reason": step.get("reason")}
        return {"type": typ or "unknown", "raw": step}

    def flow_start(self, kind):
        if kind == "voice":
            entry = self.voice_entry()
            if not entry:
                raise RuntimeError("ElevenLabs не подключён")
            step = self.rest("POST", "/config/config_entries/options/flow", {"handler": entry, "show_advanced_options": True})
        elif kind == "brain":
            entry, stype, sub = self.brain_target()
            step = self.rest("POST", "/config/config_entries/subentries/flow",
                             {"handler": [entry, stype], "show_advanced_options": True, "source": "reconfigure",
                              "subentry_id": sub})
        else:
            raise RuntimeError("неизвестная настройка")
        return self._shape(kind, step)

    def _base(self, kind):
        return "/config/config_entries/options/flow/" if kind == "voice" else "/config/config_entries/subentries/flow/"

    def flow_step(self, flow_id, data):
        kind = self.flows.get(flow_id)
        if not kind:
            raise RuntimeError("форма устарела, откройте заново")
        step = self._shape(kind, self.rest("POST", self._base(kind) + flow_id, data or {}))
        if kind == "voice" and step.get("type") == "done":
            self.sync_pipeline_voice()
        return step

    def sync_pipeline_voice(self):
        """The pipeline stores its own voice, which wins over the integration's: keep it equal to ElevenLabs' choice."""
        step = self.flow_start("voice")  # the options flow shows the saved voice; read it and close
        voice = next((f["value"] for f in step.get("fields", []) if f["name"] == "voice"), None)
        self.flow_abort(step.get("flow_id"))
        pipe = self.pipeline()
        if voice and pipe and pipe.get("tts_voice") != voice:
            keys = ("conversation_engine", "conversation_language", "language", "name", "stt_engine", "stt_language",
                    "tts_engine", "tts_language", "tts_voice", "wake_word_entity", "wake_word_id", "prefer_local_intents")
            payload = {k: pipe.get(k) for k in keys if k in pipe}
            payload["tts_voice"] = voice
            self.ha.request({"type": "assist_pipeline/pipeline/update", "pipeline_id": pipe["id"], **payload})
        if self.on_voice_change:
            self.on_voice_change()
        return voice

    def flow_abort(self, flow_id):
        kind = self.flows.pop(flow_id, None)
        if kind:
            try:
                self.rest("DELETE", self._base(kind) + flow_id)
            except Exception as exc:  # pylint: disable=broad-except
                log.info("abort %s: %s", flow_id, exc)
        return {"ok": True}

    # -------------------------------------------------------------- preview
    def preview(self, voice=None, model=None, text=None):
        """Synthesize a sample with the given voice and return (bytes, content type)."""
        pipe = self.pipeline() or {}
        engine = pipe.get("tts_engine") or "tts.elevenlabs_text_to_speech"
        text = (text or "Добрый вечер, сэр. Все системы в норме. Чем могу помочь?")[:300]
        opts = {k: v for k, v in (("voice", voice), ("model", model)) if v}
        body = {"engine_id": engine, "message": text, "language": pipe.get("tts_language") or "ru", "options": opts}
        try:
            url = self.rest("POST", "/tts_get_url", body)["path"]
        except RuntimeError:
            body["options"] = {k: v for k, v in opts.items() if k == "voice"}
            url = self.rest("POST", "/tts_get_url", body)["path"]
        token = getattr(self.ha, "token", "") or os.environ.get("SUPERVISOR_TOKEN", "")
        req = urllib.request.Request(REST.removesuffix("/api") + url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
            data, ctype = resp.read(), resp.headers.get("Content-Type") or "audio/mpeg"
        if len(data) < 500:
            raise RuntimeError("озвучка пустая")
        return data, ctype

    # ------------------------------------------------------- prompt patch
    def prompt_replace(self, old, new):
        """Replace one exact piece of the agent's instructions, keeping every other setting."""
        step = self.flow_start("brain")
        if step.get("type") != "form":
            raise RuntimeError("форма агента не открылась")
        data = {f["name"]: f["value"] for f in step["fields"] if f["value"] is not None}
        prompt = data.get("prompt") or ""
        if prompt.count(old) != 1:
            self.flow_abort(step["flow_id"])
            raise RuntimeError(f"фрагмент найден {prompt.count(old)} раз, нужен ровно 1")
        data["prompt"] = prompt.replace(old, new)
        step = self.flow_step(step["flow_id"], data)
        while step.get("type") == "form":  # later forms: keep their current values
            step = self.flow_step(step["flow_id"], {f["name"]: f["value"] for f in step["fields"] if f["value"] is not None})
        if step.get("type") != "done":
            raise RuntimeError(f"не сохранилось: {step}")
        return {"ok": True}
