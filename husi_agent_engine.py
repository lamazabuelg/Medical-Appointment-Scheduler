#!/usr/bin/env python3
"""
Motor Multiagéntico Autónomo HUSI (100% Python)
Hospital Universitario San Ignacio - agendatucita.husi.org.co/paciente

Características:
- Cero secretos o credenciales quemadas: Lee 100% desde archivo .env o variables de entorno.
- Cero datos simulados o mockeados: Consulta la API real de HUSI en tiempo real.
- Cobertura Multi-Cita Completa: Mapea, sondea y evalúa CADA UNA de las citas activas
  registradas en la cuenta del paciente (ej. 2 de Gastroenterología y 1 de Oftalmología).
- Parametrización total:
  * URL de destino (HUSI_BASE_URL)
  * Credenciales de acceso (HUSI_TIPO_DOC, HUSI_DOC_NUM, HUSI_PASSWORD)
  * Criterios de reprogramación:
    - Horario: Mañana (7-12), Tarde (12-18) o Indiferente
    - Doctor: Mismo doctor (same_doctor), cualquiera o doctor específico
    - Modalidad: Presencial, Virtual o Indiferente
    - Días mínimos de adelanto y fecha máxima límite
  * Frecuencia de ejecución periódica (POLLING_INTERVAL_MINUTES)
"""

import os
import sys
import time
import json
import argparse
import urllib.request
import urllib.parse
import unicodedata
from datetime import datetime, timedelta

def _norm_text(s):
    """Normaliza texto a minúsculas sin tildes para comparación de filtros."""
    return "".join(c for c in unicodedata.normalize("NFKD", str(s or "")) if not unicodedata.combining(c)).lower()

def load_env_file(filepath=".env"):
    """Cargador nativo de archivo .env sin dependencias externas."""
    if not os.path.exists(filepath):
        return
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                # Solo asignar si no existe ya en el entorno
                if key not in os.environ:
                    os.environ[key] = val
    except Exception as e:
        print(f"[Aviso] No se pudo leer {filepath}: {e}", file=sys.stderr)

# Cargar .env al iniciar
load_env_file()

class HusiConfig:
    """Configuración centralizada y parametrizable del sistema."""
    def __init__(self, cli_args=None):
        self.base_url = (cli_args.url if cli_args and cli_args.url else None) or os.environ.get("HUSI_BASE_URL", "https://agendatucita.husi.org.co").rstrip("/")
        self.doc_type = (cli_args.doc_type if cli_args and cli_args.doc_type else None) or os.environ.get("HUSI_TIPO_DOC", "1")
        self.doc_num = (cli_args.doc_num if cli_args and cli_args.doc_num else None) or os.environ.get("HUSI_DOC_NUM", "")
        self.password = (cli_args.password if cli_args and cli_args.password else None) or os.environ.get("HUSI_PASSWORD", "")
        
        # Modo de ejecución ('reschedule', 'monitor', 'dry-run', 'test-email')
        self.mode = (cli_args.mode if cli_args and getattr(cli_args, "mode", None) else None) or os.environ.get("HUSI_MODE", "reschedule").strip().lower()
        self.redact_logs = bool(cli_args and getattr(cli_args, "redact_logs", False)) or os.environ.get("REDACT_LOGS", "false").strip().lower() in ("1", "true", "yes", "si")

        # Criterios de reprogramación (por defecto 'any' para máxima oportunidad de adelanto)
        self.preferred_time = (cli_args.time if cli_args and cli_args.time else None) or os.environ.get("PREFERENCIA_HORARIO", "any").lower() # morning, afternoon, any
        self.preferred_doctor = (cli_args.doctor if cli_args and cli_args.doctor else None) or os.environ.get("PREFERENCIA_DOCTOR", "any") # same_doctor, any, o nombre del profesional
        self.modality = (cli_args.modality if cli_args and cli_args.modality else None) or os.environ.get("MODALIDAD", "presencial").lower() # presencial, virtual, any
        self.min_days_earlier = int(os.environ.get("MIN_DAYS_EARLIER", "1"))
        self.min_date = (cli_args.min_date if cli_args and getattr(cli_args, "min_date", None) else None) or os.environ.get("FECHA_MINIMA", "").strip()
        self.max_date = (cli_args.max_date if cli_args and getattr(cli_args, "max_date", None) else None) or os.environ.get("FECHA_MAXIMA", "").strip()

        # Filtro opcional de servicios activos a monitorear/reprogramar (vacío = todas las citas activas)
        raw_filter = os.environ.get("TARGET_SERVICE_FILTER", "").lstrip("\ufeff").strip()
        self.target_service_filter = [_norm_text(s.strip()) for s in raw_filter.split(",") if s.strip()]
        raw_exclude = os.environ.get("EXCLUDE_SERVICE_FILTER", "").lstrip("\ufeff").strip()
        self.exclude_service_filter = [_norm_text(s.strip()) for s in raw_exclude.split(",") if s.strip()]

        # Agendamiento opcional de citas nuevas (ej. servicios con orden pendiente)
        self.auto_book_new_appointments = os.environ.get("AUTO_BOOK_NEW_APPOINTMENTS", "false").strip().lower() in ("1", "true", "yes", "si")
        self.new_appointment_max_date = os.environ.get("NEW_APPOINTMENT_MAX_DATE", "").strip() or self.max_date
        self.medical_order_number = os.environ.get("MEDICAL_ORDER_NUMBER", "").strip()
        self.medical_order_date = os.environ.get("MEDICAL_ORDER_DATE", "").strip()
        self.new_appointment_targets = []
        raw_targets = os.environ.get("NEW_APPOINTMENT_TARGETS", "").lstrip("\ufeff").strip()
        if raw_targets:
            try:
                parsed_targets = json.loads(raw_targets)
                if isinstance(parsed_targets, list):
                    self.new_appointment_targets = [t for t in parsed_targets if isinstance(t, dict) and t.get("serviceID") and t.get("specialtyID")]
            except Exception as e:
                print(f"[Aviso] NEW_APPOINTMENT_TARGETS no es un JSON válido: {e}", file=sys.stderr)

        # Frecuencia de sondeo
        self.polling_interval_minutes = int(cli_args.interval if cli_args and cli_args.interval else os.environ.get("POLLING_INTERVAL_MINUTES", "5"))

        # Notificaciones
        self.notification_channel = os.environ.get("NOTIFICATION_CHANNEL", "email")
        self.notification_email = os.environ.get("NOTIFICATION_EMAIL", "")
        self.ntfy_topic = os.environ.get("NTFY_TOPIC", "husi-citas-alertas")
        self.telegram_bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
        self.gemini_api_key = os.environ.get("GEMINI_API_KEY", "")

    def validate(self):
        errors = []
        if not self.doc_num:
            errors.append("Falta HUSI_DOC_NUM en .env o parámetros")
        if not self.password:
            errors.append("Falta HUSI_PASSWORD en .env o parámetros")
        return errors

class HusiScraperAgent:
    """Agente Scraper: Autenticación oficial y sondeo de agenda en HUSI."""
    def __init__(self, config: HusiConfig):
        self.config = config
        self.token = None
        self.patient_name = None
        self.patient_id = None

    def _request_json(self, req, timeout=10, retries=2):
        """Ejecuta una petición HTTP con reintentos rápidos ante fallos transitorios de red/DNS (no reintenta HTTP 4xx/5xx)."""
        last_err = None
        for attempt in range(retries):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="ignore")
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError:
                raise
            except Exception as e:
                last_err = e
                if attempt < retries - 1:
                    time.sleep(1)
        raise last_err

    def autenticar(self):
        url = f"{self.config.base_url}/token"
        payload = {
            "grant_type": "password",
            "userName": self.config.doc_num,
            "userType": self.config.doc_type,
            "password": self.config.password
        }
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HUSI-Agent/2.0"
            }
        )
        try:
            resp_data = self._request_json(req, timeout=10)
            self.token = resp_data.get("access_token")
            return True, "Autenticación exitosa en servidor HUSI"
        except urllib.error.HTTPError as e:
            return False, f"HTTP Error {e.code}: {e.read().decode('utf-8', errors='ignore')}"
        except Exception as e:
            return False, f"Error de red al conectar a HUSI: {str(e)}"

    def obtener_perfil_paciente(self):
        """Consulta el perfil del usuario autenticado para obtener patientID y nombre si aún faltan."""
        if not self.token:
            return
        url = f"{self.config.base_url}/paciente/user/current/"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HUSI-Agent/2.0"
            }
        )
        try:
            data = self._request_json(req, timeout=12)
            if isinstance(data, dict):
                if not self.patient_id:
                    self.patient_id = data.get("userID") or data.get("patientID") or data.get("id")
                if not self.patient_name:
                    full_name = data.get("fullName") or data.get("name") or ""
                    if not full_name and data.get("firstName"):
                        full_name = " ".join(filter(None, [data.get("firstName"), data.get("lastName")]))
                    if full_name:
                        self.patient_name = full_name
        except Exception as e:
            print(f"[Scraper] Aviso al consultar perfil del paciente: {e}", file=sys.stderr)

    def obtener_plan_paciente(self, citas_activas):
        """Obtiene el planID real del paciente desde citas activas o históricas."""
        for c in (citas_activas or []):
            if c.get("planID"):
                return c.get("planID")
        if not self.token:
            return None
        now_ts = int(datetime.now().timestamp() * 1000)
        url = f"{self.config.base_url}/api/appointment?getActiveStates=false&size=10&_t={now_ts}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HUSI-Agent/2.0"
            }
        )
        try:
            data = self._request_json(req, timeout=12)
            for c in data.get("data", []):
                if not self.patient_id and c.get("patientID"):
                    self.patient_id = c.get("patientID")
                if not self.patient_name and c.get("patient"):
                    self.patient_name = c.get("patient")
                if c.get("planID"):
                    return c.get("planID")
        except Exception as e:
            print(f"[Scraper] Aviso al obtener planID histórico: {e}", file=sys.stderr)
        return None

    def obtener_citas_activas(self):
        if not self.token:
            return []
        # Parámetros oficiales del portal web de HUSI para traer ÚNICAMENTE citas vigentes activas
        # Evita cualquier cita cancelada o histórica y salta cualquier caché intermedio
        now_ts = int(datetime.now().timestamp() * 1000)
        params = {
            "getActiveStates": "true",
            "isSequential": "true",
            "includeBlockDates": "true",
            "size": "50",
            "onlyMain": "true",
            "_t": str(now_ts)
        }
        url = f"{self.config.base_url}/api/appointment?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HUSI-Agent/2.0"
            }
        )
        try:
            data = self._request_json(req, timeout=10)
            raw_citas = data.get("data", [])
            citas = []
            for c in raw_citas:
                # Filtro de seguridad adicional: Descartar si el estado es 'C' (Cancelado) o tiene cancelCode
                if c.get("appointmentState") == "C" or c.get("cancelCode"):
                    continue

                if not self.patient_name and c.get("patient"):
                    self.patient_name = c.get("patient")
                if not self.patient_id and c.get("patientID"):
                    self.patient_id = c.get("patientID")

                start_dt = c.get("start", "")
                date_part = start_dt.split("T")[0] if "T" in start_dt else start_dt
                time_part = start_dt.split("T")[1][:5] if "T" in start_dt else ""

                citas.append({
                    "appointmentID": c.get("appointmentID"),
                    "code": c.get("code"),
                    "doctor": c.get("doctor"),
                    "doctorID": c.get("doctorID"),
                    "service": c.get("service"),
                    "serviceID": c.get("serviceID"),
                    "specialty": c.get("specialty"),
                    "specialtyID": c.get("specialtyID"),
                    "planID": c.get("planID"),
                    "attentionTypeID": c.get("attentionTypeID", 1), # 1 = Presencial
                    "date": date_part,
                    "time": time_part,
                    "location": c.get("officeName", "Consultorio HUSI"),
                    "status": "PROGRAMADA",
                    "raw_start": start_dt
                })
            return citas
        except Exception as e:
            print(f"[Scraper] Error al obtener citas activas: {e}", file=sys.stderr)
            return []

    def consultar_disponibilidad_servicio(self, service_id, plan_id, specialty_id, attention_type_id=1, exclude_appt_id=None):
        """Consulta la disponibilidad REAL en HUSI para cualquier combinación de servicio, plan y especialidad."""
        if not self.token or not service_id or not specialty_id:
            return []

        now_ts = int(datetime.now().timestamp() * 1000)
        params = {
            "available": "true",
            "serviceID": str(service_id),
            "specialtyID": str(specialty_id),
            "attentionTypeID": str(attention_type_id),
            "_t": str(now_ts)
        }
        if plan_id is not None:
            params["planID"] = str(plan_id)
        if exclude_appt_id is not None:
            params["excludeAppointmentID"] = str(exclude_appt_id)

        url = f"{self.config.base_url}/paciente/scheduleavailability/get?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HUSI-Agent/2.0"
            }
        )
        try:
            data = self._request_json(req, timeout=10)
            return data.get("data", []) if isinstance(data, dict) else []
        except Exception as e:
            print(f"[Scraper] Error consultando disponibilidad para serviceID={service_id} planID={plan_id}: {e}", file=sys.stderr)
            return []

    def consultar_disponibilidad_real(self, cita):
        """Consulta la disponibilidad REAL en HUSI para el servicio y especialidad específicos de una cita."""
        if not self.token or not cita:
            return []
        return self.consultar_disponibilidad_servicio(
            service_id=cita.get("serviceID"),
            plan_id=cita.get("planID"),
            specialty_id=cita.get("specialtyID"),
            attention_type_id=cita.get("attentionTypeID", 1),
            exclude_appt_id=cita.get("appointmentID")
        )

    def _validar_respuesta_mutacion(self, resp_text):
        """Valida que una respuesta HTTP 200 de POST/PUT /api/appointment no contenga un error lógico."""
        txt = (resp_text or "").strip()
        if not txt:
            return True, ""
        try:
            parsed = json.loads(txt)
        except Exception:
            return True, ""
        if isinstance(parsed, dict):
            if parsed.get("success") is False or parsed.get("ok") is False:
                return False, f"HUSI indicó fallo en la operación: {txt[:300]}"
            for err_key in ("error", "errors", "exceptionMessage", "ExceptionMessage"):
                err_val = parsed.get(err_key)
                if err_val:
                    return False, f"HUSI devolvió error ({err_key}): {txt[:300]}"
            if parsed.get("appointmentState") == "C" or parsed.get("cancelCode"):
                return False, f"HUSI devolvió la cita en estado cancelado: {txt[:300]}"
        return True, ""

    def agendar_nueva_cita(self, target, slot, plan_id):
        """Ejecuta el agendamiento de una nueva cita en el backend de HUSI via POST /api/appointment
        y verifica contra obtener_citas_activas() que la cita realmente quedó persistida."""
        if not self.token:
            return False, "Sin token de sesión HUSI"
        if not self.patient_id:
            self.obtener_perfil_paciente()
        if not self.patient_id:
            return False, "No se pudo determinar patientID para agendar nueva cita"

        url = f"{self.config.base_url}/api/appointment"
        raw_s = slot.get("raw") or slot
        schedule_id = slot.get("scheduleID") or slot.get("id") or raw_s.get("scheduleID") or raw_s.get("id")
        dt_raw = slot.get("dateTime") or slot.get("start") or f"{slot.get('date')}T{slot.get('time')}:00"
        start_time = dt_raw[:16] if len(dt_raw) >= 16 else dt_raw

        payload = {
            "planID": plan_id,
            "serviceID": target.get("serviceID"),
            "specialtyID": target.get("specialtyID"),
            "entityID": raw_s.get("entityID", 7),
            "patientID": self.patient_id,
            "doctorID": raw_s.get("userID") or raw_s.get("doctorID"),
            "start": start_time,
            "state": "A",
            "attentionTypeID": slot.get("attentionTypeID", target.get("attentionTypeID", 1)),
            "scheduleQty": 1,
            "isEmbedded": "1"
        }
        if schedule_id is not None:
            payload["scheduleID"] = schedule_id
        if raw_s.get("appointmentTypeID") is not None:
            payload["appointmentTypeID"] = raw_s.get("appointmentTypeID")
        if self.config.medical_order_number:
            payload["medicalOrder"] = self.config.medical_order_number
        if self.config.medical_order_date:
            payload["medicalOrderDate"] = self.config.medical_order_date

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json;charset=UTF-8",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HUSI-Agent/2.0",
                "Referer": f"{self.config.base_url}/paciente/agendamiento",
                "Origin": self.config.base_url
            },
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp_text = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            return False, f"HTTP Error {e.code} al agendar nueva cita en HUSI: {err_body}"
        except Exception as e:
            return False, f"Error al ejecutar POST de nueva cita: {str(e)}"

        ok_resp, err_resp = self._validar_respuesta_mutacion(resp_text)
        if not ok_resp:
            return False, err_resp

        # Verificación real contra el portal: confirmar que la cita apareció en Próximas (citas activas)
        time.sleep(1.5)
        citas_verificacion = self.obtener_citas_activas()
        target_sid = target.get("serviceID")
        expected_date = slot.get("date")
        matched = None
        for c in citas_verificacion:
            if c.get("serviceID") == target_sid:
                if not expected_date or c.get("date") == expected_date:
                    matched = c
                    break
        if not matched:
            for c in citas_verificacion:
                if c.get("serviceID") == target_sid:
                    matched = c
                    break
        if not matched:
            return (
                False,
                f"HUSI respondió HTTP 200 pero la cita (serviceID={target_sid}) NO apareció en citas activas "
                f"(posible rechazo silencioso o paso pendiente en portal). Respuesta: {resp_text[:300]}"
            )
        return (
            True,
            f"Cita nueva verificada en citas activas HUSI (appointmentID={matched.get('appointmentID')}, "
            f"fecha={matched.get('date')} {matched.get('time')}): {resp_text[:300]}"
        )

    def reprogramar_cita(self, cita, slot):
        """Ejecuta la confirmación de reprogramación en el backend de HUSI via PUT /api/appointment
        y verifica contra obtener_citas_activas() que el cambio de fecha/hora realmente se aplicó."""
        if not self.token:
            return False, "Sin token de sesión HUSI"

        url = f"{self.config.base_url}/api/appointment"
        schedule_id = slot.get("scheduleID") or slot.get("id")
        dt_raw = slot.get("dateTime") or slot.get("start") or f"{slot.get('date')}T{slot.get('time')}:00"
        start_time = dt_raw[:16] if len(dt_raw) >= 16 else dt_raw
        raw_s = slot.get("raw") or slot

        payload = {
            "appointmentID": cita.get("appointmentID"),
            "scheduleID": schedule_id,
            "patientID": self.patient_id,
            "planID": cita.get("planID"),
            "serviceID": cita.get("serviceID"),
            "specialtyID": cita.get("specialtyID"),
            "entityID": raw_s.get("entityID", 7),
            "doctorID": raw_s.get("userID") or raw_s.get("doctorID"),
            "attentionTypeID": cita.get("attentionTypeID", 1),
            "appointmentTypeID": raw_s.get("appointmentTypeID", 404),
            "start": start_time,
            "state": "A",
            "isReschedule": True,
            "appointmentRescheduleReasonID": 1,  # 1: Motivos personales
            "scheduleQty": 1,
            "isEmbedded": "1"
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json;charset=UTF-8",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HUSI-Agent/2.0",
                "Referer": f"{self.config.base_url}/paciente/cita/reprogramar",
                "Origin": self.config.base_url
            },
            method="PUT"
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp_text = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            return False, f"HTTP Error {e.code} al reprogramar en HUSI: {err_body}"
        except Exception as e:
            return False, f"Error al ejecutar PUT de reprogramación: {str(e)}"

        ok_resp, err_resp = self._validar_respuesta_mutacion(resp_text)
        if not ok_resp:
            return False, err_resp

        # Verificación real contra el portal: confirmar que la cita cambió a la nueva fecha/hora
        time.sleep(1.5)
        citas_verificacion = self.obtener_citas_activas()
        expected_date = slot.get("date")
        expected_time = slot.get("time")
        target_sid = cita.get("serviceID")
        matched = None
        for c in citas_verificacion:
            if c.get("serviceID") == target_sid and c.get("date") == expected_date:
                if not expected_time or c.get("time") == expected_time:
                    matched = c
                    break
        if not matched:
            return (
                False,
                f"HUSI respondió HTTP 200 pero la reprogramación a {expected_date} {expected_time} NO se reflejó en citas activas "
                f"(serviceID={target_sid}). Respuesta: {resp_text[:300]}"
            )
        return (
            True,
            f"Reprogramación verificada en citas activas HUSI (appointmentID={matched.get('appointmentID')}, "
            f"nueva fecha={matched.get('date')} {matched.get('time')}): {resp_text[:300]}"
        )

class HusiValidatorAgent:
    """Agente Validador: Aplica estrictamente los criterios de reprogramación configurados."""
    def __init__(self, config: HusiConfig):
        self.config = config

    def evaluar(self, cita_actual, slots_reales):
        # SI NO HAY CUPOS REALES, DECIR LA VERDAD: NO MOCKEAR
        if not slots_reales:
            return {
                "decision": "KEEP_CURRENT",
                "selected_slot": None,
                "reasoning": (
                    f"Sondeo en vivo completado: El sistema HUSI reporta 0 cupos disponibles en este instante "
                    f"para '{cita_actual.get('service')} - {cita_actual.get('specialty')}'. Se mantiene intacta tu cita actual del "
                    f"{cita_actual.get('date')} a las {cita_actual.get('time')} hrs con {cita_actual.get('doctor')}."
                ),
                "meets_all_criteria": False,
                "slots_checked_count": 0
            }

        try:
            fecha_actual_dt = datetime.strptime(cita_actual.get("date"), "%Y-%m-%d").date()
        except Exception:
            fecha_actual_dt = datetime.now().date()

        candidatos_aprobados = []

        for s in slots_reales:
            # En la API de HUSI, la fecha y hora vienen en 'dateTime' (ej. '2026-11-30T08:00:00')
            dt_raw = s.get("dateTime") or s.get("start") or s.get("date") or ""
            if "T" in dt_raw:
                parts = dt_raw.split("T")
                slot_date_str = parts[0]
                slot_time_str = parts[1][:5]
            else:
                slot_date_str = s.get("date", "")
                slot_time_str = s.get("time", "")

            # Doctor en HUSI viene como 'doctorName' o 'doctor'
            slot_doctor = s.get("doctorName") or s.get("doctor") or ""

            # Modalidad en HUSI: 'attentionTypeIds': [1] (1 = Presencial, 2 = Telemedicina)
            att_types = s.get("attentionTypeIds") or [s.get("attentionTypeID", 1)]
            slot_attention_type = att_types[0] if isinstance(att_types, list) and len(att_types) > 0 else 1

            try:
                slot_date_dt = datetime.strptime(slot_date_str, "%Y-%m-%d").date()
            except Exception:
                continue

            # 0. Criterio de Seguridad: Nunca agendar en fechas pasadas
            if slot_date_dt < datetime.now().date():
                continue

            # 0b. Criterio de Fecha Mínima (opcional)
            if self.config.min_date:
                try:
                    min_dt = datetime.strptime(self.config.min_date, "%Y-%m-%d").date()
                    if slot_date_dt < min_dt:
                        continue
                except Exception:
                    pass

            # 1. Criterio de Fecha: Debe ser anterior a la cita actual
            dias_adelanto = (fecha_actual_dt - slot_date_dt).days
            if dias_adelanto < self.config.min_days_earlier:
                continue

            # 2. Criterio de Fecha Máxima
            if self.config.max_date:
                try:
                    max_dt = datetime.strptime(self.config.max_date, "%Y-%m-%d").date()
                    if slot_date_dt > max_dt:
                        continue
                except Exception:
                    pass

            # 3. Criterio de Horario (Mañana vs Tarde vs Indiferente)
            hour = 0
            if slot_time_str and ":" in slot_time_str:
                try:
                    hour = int(slot_time_str.split(":")[0])
                except Exception:
                    hour = 0
            if self.config.preferred_time == "morning" and hour >= 12:
                continue
            if self.config.preferred_time == "afternoon" and hour < 12:
                continue

            # 4. Criterio de Doctor (Mismo doctor vs Cualquiera)
            if self.config.preferred_doctor == "same_doctor":
                current_doc = cita_actual.get("doctor") or ""
                # Si el usuario quiere el mismo doctor, verificar coincidencia con el doctor asignado a ESTA cita
                if current_doc and not any(part.lower() in slot_doctor.lower() for part in current_doc.split() if len(part) > 3):
                    continue
            elif self.config.preferred_doctor != "any" and self.config.preferred_doctor:
                if self.config.preferred_doctor.lower() not in slot_doctor.lower():
                    continue

            # 5. Criterio de Modalidad (Presencial vs Virtual)
            if self.config.modality == "presencial" and slot_attention_type == 2:
                continue
            if self.config.modality == "virtual" and slot_attention_type != 2:
                continue

            candidatos_aprobados.append({
                "id": s.get("scheduleID") or s.get("id"),
                "scheduleID": s.get("scheduleID") or s.get("id"),
                "date": slot_date_str,
                "time": slot_time_str,
                "dateTime": dt_raw,
                "doctor": slot_doctor,
                "daysEarlier": dias_adelanto,
                "attentionTypeID": slot_attention_type,
                "room": f"Consultorio {s.get('officeID', 'HUSI')}",
                "raw": s
            })

        if not candidatos_aprobados:
            return {
                "decision": "KEEP_CURRENT",
                "selected_slot": None,
                "reasoning": (
                    f"Se detectaron {len(slots_reales)} cupos en el portal para '{cita_actual.get('service')}', "
                    f"pero ninguno cumplió con todos tus criterios configurados "
                    f"(Horario: {self.config.preferred_time}, Doctor: {self.config.preferred_doctor}, "
                    f"Modalidad: {self.config.modality}, Mín Fecha: {self.config.min_date or 'Sin límite'}, "
                    f"Máx Fecha: {self.config.max_date or 'Sin límite'}). "
                    f"Se preserva la cita actual del {cita_actual.get('date')} {cita_actual.get('time')}."
                ),
                "meets_all_criteria": False,
                "slots_checked_count": len(slots_reales)
            }

        # Elegir el que tenga mayor adelanto de días
        candidatos_aprobados.sort(key=lambda x: x["daysEarlier"], reverse=True)
        mejor = candidatos_aprobados[0]

        return {
            "decision": "CONFIRM_RESCHEDULE",
            "selected_slot": mejor,
            "reasoning": (
                f"¡Cupo óptimo encontrado en HUSI para '{cita_actual.get('service')}'! "
                f"Fecha: {mejor['date']} a las {mejor['time']} ({mejor['doctor']}). "
                f"Adelanta la cita {mejor['daysEarlier']} días respecto a la fecha actual ({cita_actual.get('date')}) "
                f"y cumple al 100% con horario ({self.config.preferred_time}) y modalidad ({self.config.modality})."
            ),
            "meets_all_criteria": True,
            "days_earlier": mejor["daysEarlier"],
            "slots_checked_count": len(slots_reales)
        }

    def evaluar_nueva_cita(self, target, slots_reales):
        """Evalúa cupos disponibles para agendar una cita NUEVA respetando FECHA_MINIMA, fecha máxima y preferencias."""
        target_name = target.get("name") or f"Servicio {target.get('serviceID')}"
        if not slots_reales:
            return {
                "decision": "NO_VALID_SLOTS",
                "selected_slot": None,
                "reasoning": f"Sondeo en vivo completado: 0 cupos disponibles para tu plan en '{target_name}'.",
                "meets_all_criteria": False,
                "slots_checked_count": 0
            }

        candidatos_aprobados = []
        max_date_str = self.config.new_appointment_max_date

        for s in slots_reales:
            dt_raw = s.get("dateTime") or s.get("start") or s.get("date") or ""
            if "T" in dt_raw:
                parts = dt_raw.split("T")
                slot_date_str = parts[0]
                slot_time_str = parts[1][:5]
            else:
                slot_date_str = s.get("date", "")
                slot_time_str = s.get("time", "")

            slot_doctor = s.get("doctorName") or s.get("doctor") or ""
            att_types = s.get("attentionTypeIds") or [s.get("attentionTypeID", 1)]
            slot_attention_type = att_types[0] if isinstance(att_types, list) and len(att_types) > 0 else 1

            try:
                slot_date_dt = datetime.strptime(slot_date_str, "%Y-%m-%d").date()
            except Exception:
                continue

            if slot_date_dt < datetime.now().date():
                continue

            if self.config.min_date:
                try:
                    min_dt = datetime.strptime(self.config.min_date, "%Y-%m-%d").date()
                    if slot_date_dt < min_dt:
                        continue
                except Exception:
                    pass

            if max_date_str:
                try:
                    max_dt = datetime.strptime(max_date_str, "%Y-%m-%d").date()
                    if slot_date_dt > max_dt:
                        continue
                except Exception:
                    pass

            hour = 0
            if slot_time_str and ":" in slot_time_str:
                try:
                    hour = int(slot_time_str.split(":")[0])
                except Exception:
                    hour = 0
            if self.config.preferred_time == "morning" and hour >= 12:
                continue
            if self.config.preferred_time == "afternoon" and hour < 12:
                continue

            if self.config.preferred_doctor not in ("any", "same_doctor", "") and self.config.preferred_doctor:
                if self.config.preferred_doctor.lower() not in slot_doctor.lower():
                    continue

            if self.config.modality == "presencial" and slot_attention_type == 2:
                continue
            if self.config.modality == "virtual" and slot_attention_type != 2:
                continue

            candidatos_aprobados.append({
                "id": s.get("scheduleID") or s.get("id"),
                "scheduleID": s.get("scheduleID") or s.get("id"),
                "date": slot_date_str,
                "time": slot_time_str,
                "dateTime": dt_raw,
                "doctor": slot_doctor,
                "attentionTypeID": slot_attention_type,
                "room": f"Consultorio {s.get('officeID', 'HUSI')}",
                "raw": s
            })

        if not candidatos_aprobados:
            return {
                "decision": "NO_VALID_SLOTS",
                "selected_slot": None,
                "reasoning": (
                    f"Se detectaron {len(slots_reales)} cupos para '{target_name}', pero ninguno cumplió los criterios "
                    f"(Mín Fecha: {self.config.min_date or 'Sin límite'}, Máx Fecha: {max_date_str or 'Sin límite'}, "
                    f"Horario: {self.config.preferred_time}, Modalidad: {self.config.modality})."
                ),
                "meets_all_criteria": False,
                "slots_checked_count": len(slots_reales)
            }

        candidatos_aprobados.sort(key=lambda x: (x["date"], x["time"]))
        mejor = candidatos_aprobados[0]

        return {
            "decision": "CONFIRM_BOOK",
            "selected_slot": mejor,
            "reasoning": (
                f"¡Cupo válido encontrado en HUSI para agendar '{target_name}'! "
                f"Fecha: {mejor['date']} a las {mejor['time']} ({mejor['doctor']})."
            ),
            "meets_all_criteria": True,
            "slots_checked_count": len(slots_reales)
        }

class HusiNotifierAgent:
    """Agente Notificador: Dispara alertas reales si se confirma una cita o en estado del sondeo."""
    def __init__(self, config: HusiConfig):
        self.config = config

    def _enviar_alerta(self, titulo, mensaje):
        # 1. Enviar correo electrónico real via SMTP si hay credenciales configuradas
        smtp_user = (os.environ.get("SMTP_USER") or os.environ.get("EMAIL_USER") or "").strip()
        smtp_pass = (os.environ.get("SMTP_PASS") or os.environ.get("EMAIL_PASS") or os.environ.get("EMAIL_APP_PASSWORD") or "").strip()
        smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip()
        smtp_port = int(os.environ.get("SMTP_PORT", "587"))
        recipient = (self.config.notification_email or "").strip()
        email_sent = False

        if smtp_user and smtp_pass and recipient:
            import ssl
            import smtplib
            from email.mime.multipart import MIMEMultipart
            from email.mime.text import MIMEText

            msg = MIMEMultipart()
            msg['From'] = f"HUSI Bot <{smtp_user}>"
            msg['To'] = recipient
            msg['Subject'] = titulo
            msg.attach(MIMEText(mensaje, 'plain', 'utf-8'))
            context = ssl.create_default_context()

            def _try_port(port, use_ssl):
                stage = "connect"
                try:
                    if use_ssl:
                        with smtplib.SMTP_SSL(smtp_host, port, timeout=15, context=context) as server:
                            stage = "ehlo"
                            server.ehlo()
                            stage = "login"
                            server.login(smtp_user, smtp_pass)
                            stage = "send"
                            server.send_message(msg)
                    else:
                        with smtplib.SMTP(smtp_host, port, timeout=15) as server:
                            stage = "ehlo"
                            server.ehlo()
                            stage = "starttls"
                            server.starttls(context=context)
                            stage = "ehlo_tls"
                            server.ehlo()
                            stage = "login"
                            server.login(smtp_user, smtp_pass)
                            stage = "send"
                            server.send_message(msg)
                    return True
                except Exception as e:
                    print(f"[Notifier] Error SMTP en etapa '{stage}' (puerto {port}): {type(e).__name__}: {e}", file=sys.stderr)
                    return False

            if smtp_port == 465:
                email_sent = _try_port(465, use_ssl=True)
            else:
                email_sent = _try_port(smtp_port, use_ssl=False)
                if not email_sent:
                    email_sent = _try_port(465, use_ssl=True)

            if email_sent:
                if self.config.redact_logs:
                    print("[Notifier] Correo SMTP enviado exitosamente.")
                else:
                    print(f"[Notifier] Correo SMTP enviado exitosamente a {recipient}")

        # 2. ntfy.sh push alert (gratuita e inmediata a celular y navegador)
        ntfy_sent = False
        try:
            req = urllib.request.Request(
                f"https://ntfy.sh/{self.config.ntfy_topic}",
                data=mensaje.encode("utf-8"),
                headers={
                    "Title": titulo.encode("ascii", "ignore").decode("ascii") or "HUSI Cita Confirmada",
                    "Priority": "urgent",
                    "Tags": "hospital,white_check_mark"
                }
            )
            with urllib.request.urlopen(req, timeout=8) as r:
                if 200 <= r.status < 300:
                    ntfy_sent = True
                    print(f"[Notifier] Push ntfy.sh enviado exitosamente (HTTP {r.status})")
        except Exception as e:
            print(f"[Notifier] Aviso ntfy.sh: {e}", file=sys.stderr)

        return email_sent

    def notificar_reprogramacion(self, cita_antigua, nueva_cita, paciente):
        titulo = f"✅ ¡Cita de {cita_antigua.get('specialty')} en HUSI Reprogramada con Éxito!"
        mensaje = (
            f"Hola {paciente},\n\n"
            f"Tu bot autónomo ha reprogramado con éxito tu cita en el Hospital Universitario San Ignacio:\n\n"
            f"• Servicio: {cita_antigua.get('service')}\n"
            f"• Especialidad: {cita_antigua.get('specialty')}\n"
            f"• Profesional Asignado: {nueva_cita.get('doctor')}\n"
            f"• NUEVA FECHA CONFIRMADA: {nueva_cita.get('date')} a las {nueva_cita.get('time')} hrs\n"
            f"• Cita Anterior: {cita_antigua.get('date')} {cita_antigua.get('time')}\n"
            f"• Adelanto conseguido: {nueva_cita.get('daysEarlier')} días antes\n"
            f"• Ubicación: {nueva_cita.get('room') or cita_antigua.get('location')}\n\n"
            f"Puedes verificar tu confirmación oficial ingresando en:\n"
            f"https://agendatucita.husi.org.co/paciente"
        )
        email_sent = self._enviar_alerta(titulo, mensaje)
        return {
            "sent": True,
            "email_sent": email_sent,
            "recipient": self.config.notification_email,
            "timestamp": datetime.now().isoformat(),
            "specialty": cita_antigua.get("specialty"),
            "service": cita_antigua.get("service"),
            "newDate": nueva_cita.get("date"),
            "newTime": nueva_cita.get("time"),
            "doctor": nueva_cita.get("doctor")
        }

    def notificar_nueva_cita(self, target, nueva_cita, paciente):
        nombre_serv = target.get("name") or f"Servicio {target.get('serviceID')}"
        titulo = f"✅ ¡Nueva Cita de {nombre_serv} en HUSI Agendada con Éxito!"
        mensaje = (
            f"Hola {paciente},\n\n"
            f"Tu bot autónomo ha agendado una nueva cita en el Hospital Universitario San Ignacio:\n\n"
            f"• Servicio: {nombre_serv}\n"
            f"• CUPS: {target.get('cups') or 'N/A'}\n"
            f"• Profesional Asignado: {nueva_cita.get('doctor')}\n"
            f"• FECHA CONFIRMADA: {nueva_cita.get('date')} a las {nueva_cita.get('time')} hrs\n"
            f"• Ubicación: {nueva_cita.get('room') or 'Consultorio HUSI'}\n\n"
            f"Puedes verificar tu confirmación oficial ingresando en:\n"
            f"https://agendatucita.husi.org.co/paciente"
        )
        email_sent = self._enviar_alerta(titulo, mensaje)
        return {
            "sent": True,
            "email_sent": email_sent,
            "recipient": self.config.notification_email,
            "timestamp": datetime.now().isoformat(),
            "service": nombre_serv,
            "newDate": nueva_cita.get("date"),
            "newTime": nueva_cita.get("time"),
            "doctor": nueva_cita.get("doctor")
        }

    def notificar_prueba(self):
        titulo = "🧪 [PRUEBA / MUESTRA] Así recibirás la alerta de tu cita en HUSI"
        mensaje = (
            "*** ESTE ES UN CORREO DE PRUEBA (NO SE MODIFICÓ NINGUNA CITA EN EL HUSI) ***\n\n"
            "Hola,\n\n"
            "Tu configuración de correo SMTP en GitHub Actions funciona correctamente.\n"
            "Así es exactamente como recibirás el aviso cuando el bot agende o reprograme una cita real:\n\n"
            "------------------------------------------------------------\n"
            "EJEMPLO 1 — NUEVA CITA:\n"
            "• Servicio: Junta Médica Especializada\n"
            "• Profesional Asignado: PROFESIONAL ESPECIALISTA HUSI\n"
            "• FECHA CONFIRMADA: 2027-01-07 a las 10:30 hrs\n"
            "• Ubicación: Consultorio HUSI\n\n"
            "EJEMPLO 2 — REPROGRAMACIÓN:\n"
            "• Servicio: Consulta Especializada Primera Vez\n"
            "• Especialidad: Especialidad Médica HUSI\n"
            "• Profesional Asignado: PROFESIONAL ESPECIALISTA HUSI\n"
            "• NUEVA FECHA CONFIRMADA: 2026-12-28 a las 14:00 hrs\n"
            "• Cita Anterior: 2027-02-10 16:40\n"
            "• Adelanto conseguido: 44 días antes\n"
            "------------------------------------------------------------\n\n"
            "Cuando ocurra un agendamiento real podrás verificarlo en:\n"
            "https://agendatucita.husi.org.co/paciente\n"
        )
        email_sent = self._enviar_alerta(titulo, mensaje)
        return {
            "sent": True,
            "email_sent": email_sent,
            "recipient": self.config.notification_email,
            "timestamp": datetime.now().isoformat()
        }

def ejecutar_sondeo(config: HusiConfig):
    """Ejecuta una iteración completa del pipeline multiagente evaluando TODAS las citas activas."""
    inicio = datetime.now()
    scraper = HusiScraperAgent(config)
    
    auth_ok, auth_msg = scraper.autenticar()
    if not auth_ok:
        return {
            "success": False,
            "error": auth_msg,
            "timestamp": inicio.isoformat()
        }

    citas = scraper.obtener_citas_activas()
    if not scraper.patient_id or not scraper.patient_name:
        scraper.obtener_perfil_paciente()
    patient_plan_id = scraper.obtener_plan_paciente(citas)

    if not citas and not config.new_appointment_targets:
        return {
            "success": False,
            "error": "No se encontraron citas activas en HUSI para este usuario ni servicios nuevos configurados.",
            "patient": scraper.patient_name,
            "timestamp": inicio.isoformat()
        }

    validador = HusiValidatorAgent(config)
    notificador = HusiNotifierAgent(config)

    appointments_evaluated = []
    new_appointments_evaluated = []
    any_rescheduled = False
    any_booked = False
    total_slots_found = 0

    # FASE A: Verificar / Agendar citas NUEVAS configuradas en NEW_APPOINTMENT_TARGETS
    active_service_ids = {c.get("serviceID") for c in citas if c.get("serviceID")}
    satisfied_groups = set()
    for t in config.new_appointment_targets:
        t_grp = (t.get("group") or "").strip()
        if t_grp and t.get("serviceID") in active_service_ids:
            satisfied_groups.add(t_grp)

    for target in config.new_appointment_targets:
        t_sid = target.get("serviceID")
        t_spec = target.get("specialtyID")
        t_name = target.get("name") or f"Servicio {t_sid}"
        t_att = target.get("attentionTypeID", 1)
        t_plan = target.get("planID") or patient_plan_id
        t_auto_book = target.get("autoBook", True) is True
        t_group = (target.get("group") or "").strip()

        if t_sid in active_service_ids or (t_group and t_group in satisfied_groups):
            new_appointments_evaluated.append({
                "serviceID": t_sid,
                "specialtyID": t_spec,
                "name": t_name,
                "cups": target.get("cups", ""),
                "planID": t_plan,
                "group": t_group,
                "already_scheduled": True,
                "slots_found_count": 0,
                "general_slots_other_plans_count": 0,
                "booked": False,
                "validation": {
                    "decision": "ALREADY_SCHEDULED",
                    "selected_slot": None,
                    "reasoning": f"Ya existe o se acaba de agendar una cita activa del grupo '{t_group or t_name}' (se evita doble agendamiento)."
                },
                "execution": None
            })
            continue

        slots_plan = scraper.consultar_disponibilidad_servicio(
            service_id=t_sid,
            plan_id=t_plan,
            specialty_id=t_spec,
            attention_type_id=t_att
        )
        total_slots_found += len(slots_plan)

        general_other_plans_count = 0
        if len(slots_plan) == 0 and t_plan is not None and config.mode in ("dry-run", "monitor"):
            slots_any = scraper.consultar_disponibilidad_servicio(
                service_id=t_sid,
                plan_id=None,
                specialty_id=t_spec,
                attention_type_id=t_att
            )
            general_other_plans_count = len(slots_any)

        evaluacion_nueva = validador.evaluar_nueva_cita(target, slots_plan)
        if len(slots_plan) == 0 and general_other_plans_count > 0:
            evaluacion_nueva["reasoning"] += (
                f" (Nota: existen {general_other_plans_count} cupos en otros planes/particular, "
                f"pero 0 cupos habilitados para tu planID={t_plan}.)"
            )

        is_booked = False
        ejecucion_nueva = None
        if evaluacion_nueva.get("decision") == "CONFIRM_BOOK" and evaluacion_nueva.get("selected_slot"):
            if config.mode == "reschedule" and config.auto_book_new_appointments and t_auto_book:
                ok_post, msg_post = scraper.agendar_nueva_cita(target, evaluacion_nueva["selected_slot"], t_plan)
                if ok_post:
                    is_booked = True
                    any_booked = True
                    active_service_ids.add(t_sid)
                    if t_group:
                        satisfied_groups.add(t_group)
                    evaluacion_nueva["reasoning"] += (
                        " [Cita verificada en el portal HUSI. A partir del siguiente sondeo pasa automáticamente "
                        "al flujo de vigilancia de reprogramación para intentar adelantarla si aparece un cupo más temprano.]"
                    )
                    ejecucion_nueva = notificador.notificar_nueva_cita(
                        target=target,
                        nueva_cita=evaluacion_nueva["selected_slot"],
                        paciente=scraper.patient_name or "Paciente HUSI"
                    )
                    ejecucion_nueva["confirmation_details"] = msg_post
                else:
                    evaluacion_nueva["reasoning"] += f" [NO confirmada en HUSI (no se envió correo): {msg_post}]"
            else:
                evaluacion_nueva["dry_run_would_book"] = True
                if config.mode != "reschedule":
                    evaluacion_nueva["reasoning"] += f" [Modo {config.mode}: no se ejecutó POST /api/appointment]"
                elif not t_auto_book:
                    evaluacion_nueva["reasoning"] += " [Solo diagnóstico: autoBook=false para este servicio]"

        new_appointments_evaluated.append({
            "serviceID": t_sid,
            "specialtyID": t_spec,
            "name": t_name,
            "cups": target.get("cups", ""),
            "planID": t_plan,
            "autoBook": t_auto_book,
            "already_scheduled": False,
            "slots_found_count": len(slots_plan),
            "general_slots_other_plans_count": general_other_plans_count,
            "booked": is_booked,
            "validation": evaluacion_nueva,
            "execution": ejecucion_nueva
        })

    # FASE B: Procesar citas activas existentes (respetando EXCLUDE_SERVICE_FILTER y TARGET_SERVICE_FILTER)
    for cita in citas:
        combined_label = _norm_text(f"{cita.get('service') or ''} {cita.get('specialty') or ''}")
        excluded = bool(config.exclude_service_filter and any(f in combined_label for f in config.exclude_service_filter))
        not_included = bool(config.target_service_filter and not any(f in combined_label for f in config.target_service_filter))
        if excluded or not_included:
            skip_reason = (
                f"Excluida por EXCLUDE_SERVICE_FILTER ({', '.join(config.exclude_service_filter)})."
                if excluded
                else f"Omitida por TARGET_SERVICE_FILTER ({', '.join(config.target_service_filter)})."
            )
            appointments_evaluated.append({
                "appointmentID": cita.get("appointmentID"),
                "code": cita.get("code"),
                "specialty": cita.get("specialty"),
                "service": cita.get("service"),
                "serviceID": cita.get("serviceID"),
                "planID": cita.get("planID"),
                "doctor": cita.get("doctor"),
                "doctorID": cita.get("doctorID"),
                "date": cita.get("date"),
                "time": cita.get("time"),
                "location": cita.get("location"),
                "skipped_by_filter": True,
                "slots_found_count": 0,
                "slots_real": [],
                "validation": {
                    "decision": "SKIPPED_BY_FILTER",
                    "selected_slot": None,
                    "reasoning": skip_reason,
                    "meets_all_criteria": False,
                    "slots_checked_count": 0
                },
                "rescheduled": False,
                "execution": None
            })
            continue

        slots_reales = scraper.consultar_disponibilidad_real(cita)
        total_slots_found += len(slots_reales)

        evaluacion = validador.evaluar(cita, slots_reales)
        
        is_rescheduled = False
        ejecucion_info = None

        if evaluacion.get("decision") == "CONFIRM_RESCHEDULE" and evaluacion.get("selected_slot"):
            if config.mode == "reschedule":
                # Enviar solicitud oficial de reprogramación a HUSI
                success_put, msg_put = scraper.reprogramar_cita(cita, evaluacion["selected_slot"])
                if success_put:
                    is_rescheduled = True
                    any_rescheduled = True
                    ejecucion_info = notificador.notificar_reprogramacion(
                        cita_antigua=cita,
                        nueva_cita=evaluacion["selected_slot"],
                        paciente=scraper.patient_name
                    )
                    ejecucion_info["confirmation_details"] = msg_put
                else:
                    evaluacion["reasoning"] += f" [Aviso confirmación HUSI: {msg_put}]"
            else:
                evaluacion["dry_run_would_reschedule"] = True
                evaluacion["reasoning"] += f" [Modo {config.mode}: no se ejecutó PUT /api/appointment]"

        appointments_evaluated.append({
            "appointmentID": cita.get("appointmentID"),
            "code": cita.get("code"),
            "specialty": cita.get("specialty"),
            "service": cita.get("service"),
            "serviceID": cita.get("serviceID"),
            "planID": cita.get("planID"),
            "doctor": cita.get("doctor"),
            "doctorID": cita.get("doctorID"),
            "date": cita.get("date"),
            "time": cita.get("time"),
            "location": cita.get("location"),
            "skipped_by_filter": False,
            "slots_found_count": len(slots_reales),
            "slots_real": slots_reales,
            "validation": evaluacion,
            "rescheduled": is_rescheduled,
            "execution": ejecucion_info
        })

    # Médicos descubiertos por el scrapper (citas agendadas y cupos disponibles en vivo)
    discovered_doctors = []
    seen_docs = set()

    for c in citas:
        d = c.get("doctor")
        if d and d not in seen_docs:
            seen_docs.add(d)
            discovered_doctors.append({
                "name": d,
                "specialty": c.get("specialty", ""),
                "service": c.get("service", ""),
                "source": "Cita Programada",
                "isCurrent": True
            })

    for eval_item in appointments_evaluated:
        for s in eval_item.get("slots_real", []):
            d_name = s.get("doctorName") or s.get("doctor")
            if d_name and d_name not in seen_docs:
                seen_docs.add(d_name)
                discovered_doctors.append({
                    "name": d_name,
                    "specialty": eval_item.get("specialty", ""),
                    "service": eval_item.get("service", ""),
                    "source": "Cupo Disponible en HUSI",
                    "isCurrent": False
                })

    # Cita representativa para retrocompatibilidad
    primary_eval = next((e for e in appointments_evaluated if e["rescheduled"]), appointments_evaluated[0] if appointments_evaluated else {})

    return {
        "success": True,
        "is_mocked": False,
        "mode": config.mode,
        "timestamp": inicio.strftime("%Y-%m-%d %H:%M:%S"),
        "patient": scraper.patient_name or "Paciente HUSI",
        "patient_plan_id": patient_plan_id,
        "doc_number": config.doc_num,
        "base_url": config.base_url,
        "criteria": {
            "mode": config.mode,
            "preferred_time": config.preferred_time,
            "preferred_doctor": config.preferred_doctor,
            "modality": config.modality,
            "min_days_earlier": config.min_days_earlier,
            "min_date": config.min_date,
            "max_date": config.max_date,
            "new_appointment_max_date": config.new_appointment_max_date,
            "target_service_filter": config.target_service_filter,
            "auto_book_new_appointments": config.auto_book_new_appointments,
            "polling_interval_minutes": config.polling_interval_minutes
        },
        "total_appointments_tracked": len(citas),
        "all_appointments": citas,
        "appointments_evaluated": appointments_evaluated,
        "new_appointments_evaluated": new_appointments_evaluated,
        "discovered_doctors": discovered_doctors,
        "slots_found_real_count": total_slots_found,
        "rescheduled": any_rescheduled,
        "booked_new": any_booked,
        # Retrocompatibilidad
        "current_appointment": primary_eval,
        "validation": primary_eval.get("validation"),
        "execution": primary_eval.get("execution")
    }

def generar_reporte_markdown(res, redact=False):
    """Genera reporte enriquecido en Markdown para GitHub Actions Step Summary."""
    if not res.get("success"):
        err_detail = "Error al consultar el portal (revisar credenciales o conectividad)." if redact else res.get("error", "Error desconocido")
        return f"### ❌ Error en el Sondeo HUSI\n\n**Detalle:** {err_detail}"

    timestamp = res.get("timestamp", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    total_citas = res.get("total_appointments_tracked", 0)
    total_cupos = res.get("slots_found_real_count", 0)
    rescheduled = res.get("rescheduled", False)
    booked_new = res.get("booked_new", False)
    mode = res.get("mode", "reschedule")
    crit = res.get("criteria", {})

    if booked_new and rescheduled:
        status_badge = "🎉 **¡NUEVA CITA AGENDADA Y CITA REPROGRAMADA EXITOSAMENTE!**"
    elif booked_new:
        status_badge = "🎉 **¡NUEVA CITA AGENDADA EXITOSAMENTE!**"
    elif rescheduled:
        status_badge = "🎉 **¡CITA REPROGRAMADA EXITOSAMENTE!**"
    else:
        status_badge = f"✅ **Sondeo Completado (Modo `{mode}` — Citas vigentes preservadas)**"

    if redact:
        md = [
            "## 🏥 Reporte de Monitoreo HUSI (Logs Anonimizados)\n",
            f"{status_badge}\n",
            "- **Paciente:** `[ANONIMIZADO]`",
            f"- **Modo de Ejecución:** `{mode}`",
            f"- **Fecha y Hora del Sondeo:** `{timestamp}`",
            f"- **Objetivos de Cita Nueva Monitoreados:** `{len(res.get('new_appointments_evaluated', []))}`",
            f"- **Citas Activas Monitoreadas:** `{total_citas}`",
            f"- **Cupos Disponibles Detectados:** `{total_cupos}`\n",
            "### 📋 Estado General\n",
            "| Elemento | Cupos | Estado |",
            "| :--- | :---: | :--- |",
        ]
        for idx, na in enumerate(res.get("new_appointments_evaluated", []), 1):
            val_na = na.get("validation", {})
            if na.get("booked"):
                st = "🚀 **NUEVA CITA CONFIRMADA** (detalles enviados por correo privado)"
            elif na.get("already_scheduled"):
                st = "✅ Ya agendada / grupo cubierto"
            elif val_na.get("dry_run_would_book"):
                st = "🧪 Dry-run: cupo válido encontrado"
            elif na.get("slots_found_count", 0) > 0:
                st = "🔍 Cupos encontrados fuera de criterios"
            else:
                st = "⏳ Sin cupos por ahora"
            md.append(f"| Objetivo Nuevo #{idx} | **{na.get('slots_found_count', 0)}** | {st} |")

        for idx, appt in enumerate(res.get("appointments_evaluated", []), 1):
            val = appt.get("validation", {})
            slots_count = appt.get("slots_found_count", 0)
            if appt.get("rescheduled"):
                st = "🚀 **REPROGRAMADA** (detalles enviados por correo privado)"
            elif appt.get("skipped_by_filter"):
                st = "⏭️ Omitida por filtro"
            elif val.get("dry_run_would_reschedule"):
                st = "🧪 Dry-run: cupo de adelanto encontrado"
            elif slots_count > 0:
                st = "🔍 Cupos encontrados fuera de criterios"
            else:
                st = "⏳ Sin cupos por ahora"
            md.append(f"| Cita Activa #{idx} | **{slots_count}** | {st} |")

        md.append("\n### ⚙️ Criterios (Resumen Genérico)\n")
        md.append(f"- **Horario:** `{crit.get('preferred_time', 'any')}` | **Modalidad:** `{crit.get('modality', 'presencial')}`")
        md.append(f"- **Filtro Fecha Mínima:** `{'Activo' if crit.get('min_date') else 'Inactivo'}` | **Filtro Fecha Máxima:** `{'Activo' if crit.get('max_date') else 'Inactivo'}`")
        md.append("\n> 🔒 **Privacidad:** Los logs públicos están anonimizados. Todos los detalles completos se envían únicamente por correo privado al confirmarse una acción.")
        return "\n".join(md)

    patient = res.get("patient", "Paciente HUSI")
    md = []
    md.append("## 🏥 Reporte de Monitoreo de Citas Médicas - HUSI\n")
    md.append(f"{status_badge}\n")
    md.append(f"- **Paciente:** `{patient}` (planID: `{res.get('patient_plan_id')}`)")
    md.append(f"- **Modo de Ejecución:** `{mode}`")
    md.append(f"- **Fecha y Hora del Sondeo:** `{timestamp}`")
    md.append(f"- **Total de Citas Activas:** `{total_citas}`")
    md.append(f"- **Cupos Disponibles Detectados en HUSI (tu plan):** `{total_cupos}`\n")

    new_appts = res.get("new_appointments_evaluated", [])
    if new_appts:
        md.append("### 🆕 Búsqueda de Citas Nuevas (Órdenes Pendientes)\n")
        md.append("| Servicio | CUPS | Cupos (Tu Plan) | Cupos (Otros Planes) | Diagnóstico y Acción |")
        md.append("| :--- | :---: | :---: | :---: | :--- |")
        for na in new_appts:
            val_na = na.get("validation", {})
            if na.get("booked"):
                sl = val_na.get("selected_slot", {})
                diag = f"🚀 **AGENDADA AL {sl.get('date')} {sl.get('time')}** con {sl.get('doctor')}"
            elif na.get("already_scheduled"):
                diag = "✅ Ya agendada (en vigilancia de reprogramación)"
            elif val_na.get("dry_run_would_book"):
                sl = val_na.get("selected_slot", {})
                diag = f"🧪 Dry-run: agendaría {sl.get('date')} {sl.get('time')} ({sl.get('doctor')})"
            else:
                diag = val_na.get("reasoning", "Sin cupos válidos")
            md.append(f"| **{na.get('name')}** (`{na.get('serviceID')}`) | `{na.get('cups') or '-'}` | **{na.get('slots_found_count', 0)}** | {na.get('general_slots_other_plans_count', 0)} | {diag} |")
        md.append("")
    
    md.append("### 📋 Resumen por Cita Médica Agendada\n")
    md.append("| Especialidad | Servicio | Cita Actual Agendada | Cupos en HUSI | Diagnóstico y Acción | Adelanto |")
    md.append("| :--- | :--- | :--- | :---: | :--- | :---: |")

    for appt in res.get("appointments_evaluated", []):
        spec = appt.get("specialty", "N/A")
        serv = appt.get("service", "N/A")
        fecha_act = f"{appt.get('date')} {appt.get('time')}"
        doc_act = appt.get("doctor", "N/A")
        slots_count = appt.get("slots_found_count", 0)
        val = appt.get("validation", {})
        is_reprog = appt.get("rescheduled", False)

        if is_reprog:
            slot = val.get("selected_slot", {})
            decision_str = f"🚀 **REPROGRAMADA AL {slot.get('date')} {slot.get('time')}** con {slot.get('doctor')}"
            adelanto = f"**+{slot.get('daysEarlier', 0)} días**"
        elif appt.get("skipped_by_filter"):
            decision_str = "⏭️ Omitida por filtro de servicio"
            adelanto = "-"
        elif val.get("dry_run_would_reschedule"):
            slot = val.get("selected_slot", {})
            decision_str = f"🧪 Dry-run: reprogramaría al {slot.get('date')} {slot.get('time')} ({slot.get('doctor')})"
            adelanto = f"+{slot.get('daysEarlier', 0)} d"
        elif slots_count > 0:
            decision_str = "🔍 Cupos detectados pero no adelantan tu cita o no cumplen filtros"
            adelanto = "0 d"
        else:
            decision_str = "⏳ Sin cupos más cercanos en HUSI por ahora"
            adelanto = "-"

        md.append(f"| **{spec}** | {serv} | `{fecha_act}`<br>*{doc_act}* | **{slots_count}** | {decision_str} | {adelanto} |")

    md.append("\n### ⚙️ Criterios de Evaluación Configurados\n")
    crit = res.get("criteria", {})
    md.append(f"- **Modo:** `{crit.get('mode', 'reschedule')}`")
    md.append(f"- **Franja Horaria:** `{crit.get('preferred_time', 'any')}`")
    md.append(f"- **Preferencia Doctor:** `{crit.get('preferred_doctor', 'any')}`")
    md.append(f"- **Modalidad:** `{crit.get('modality', 'presencial')}`")
    md.append(f"- **Mínimo de Adelanto Exigido:** `{crit.get('min_days_earlier', 1)} día(s)`")
    md.append(f"- **Fecha Límite Mínima:** `{crit.get('min_date') or 'Sin restricción'}`")
    md.append(f"- **Fecha Límite Máxima:** `{crit.get('max_date') or 'Sin restricción'}`")
    md.append(f"- **Filtro de Servicios:** `{', '.join(crit.get('target_service_filter') or []) or 'Todos'}`\n")

    md.append("> 🔔 **Nota:** Solo recibirás correo electrónico si ocurre una **cita nueva agendada o reprogramación efectiva**.")
    return "\n".join(md)

def imprimir_reporte_consola(res, redact=False):
    """Imprime un resumen visual legible para la consola de GitHub Actions o terminal."""
    if not res.get("success"):
        err_msg = "Error en sondeo (revisar credenciales o conectividad)." if redact else res.get("error")
        print(f"\n❌ ERROR EN SONDEO: {err_msg}\n", file=sys.stderr)
        return

    if redact:
        crit = res.get("criteria", {})
        print("\n" + "=" * 80)
        print(f"🏥 HUSI MONITOR (ANONIMIZADO) - MODO: {res.get('mode', 'reschedule').upper()}")
        print("=" * 80)
        print(f"👤 Paciente: [ANONIMIZADO] | ⏱️ {res.get('timestamp')}")
        print(f"📊 Objetivos Nuevos: {len(res.get('new_appointments_evaluated', []))} | Citas Activas: {res.get('total_appointments_tracked', 0)} | Cupos Detectados: {res.get('slots_found_real_count', 0)}")
        for idx, na in enumerate(res.get("new_appointments_evaluated", []), 1):
            val_na = na.get("validation", {})
            if na.get("booked"):
                st = "🚀 NUEVA CITA CONFIRMADA (detalles enviados por correo privado)"
            elif na.get("already_scheduled"):
                st = "Ya agendada / grupo cubierto"
            elif val_na.get("dry_run_would_book"):
                st = "🧪 DRY-RUN: cupo válido encontrado"
            elif na.get("slots_found_count", 0) > 0:
                st = "Cupos detectados fuera de criterios"
            else:
                st = "Sin cupos por ahora"
            print(f"   • Objetivo Nuevo #{idx}: {na.get('slots_found_count', 0)} cupo(s) -> {st}")
        for idx, appt in enumerate(res.get("appointments_evaluated", []), 1):
            val = appt.get("validation", {})
            slots = appt.get("slots_found_count", 0)
            if appt.get("rescheduled"):
                st = "🚀 REPROGRAMADA (detalles enviados por correo privado)"
            elif appt.get("skipped_by_filter"):
                st = "Omitida por filtro"
            elif val.get("dry_run_would_reschedule"):
                st = "🧪 DRY-RUN: cupo de adelanto encontrado"
            elif slots > 0:
                st = "Cupos detectados fuera de criterios"
            else:
                st = "Sin cupos por ahora"
            print(f"   • Cita Activa #{idx}: {slots} cupo(s) -> {st}")
        print(f"⚙️ Criterios: Horario={crit.get('preferred_time')} | Modalidad={crit.get('modality')} | FiltroMínFecha={'Activo' if crit.get('min_date') else 'Inactivo'}")
        if res.get("booked_new") or res.get("rescheduled"):
            print("🎉 ESTADO FINAL: ¡ACCIÓN CONFIRMADA EN HUSI! Detalles enviados por correo privado.")
        else:
            print("✅ ESTADO FINAL: Sondeo exitoso. Sin cambios necesarios.")
        print("=" * 80 + "\n")
        return

    print("\n" + "=" * 80)
    print(f"🏥 HUSI MULTI-AGENT APPOINTMENT MONITOR - RESUMEN DE EJECUCIÓN (MODO: {res.get('mode', 'reschedule').upper()})")
    print("=" * 80)
    print(f"👤 Paciente: {res.get('patient')} | planID: {res.get('patient_plan_id')} | Cédula: CC {res.get('doc_number')}")
    print(f"⏱️ Fecha/Hora: {res.get('timestamp')}")
    print(f"📊 Citas Activas: {res.get('total_appointments_tracked', 0)} | Cupos Detectados en HUSI (tu plan): {res.get('slots_found_real_count', 0)}")
    print("-" * 80)

    new_appts = res.get("new_appointments_evaluated", [])
    if new_appts:
        print("BÚSQUEDA DE CITAS NUEVAS (ÓRDENES PENDIENTES):")
        for idx, na in enumerate(new_appts, 1):
            val_na = na.get("validation", {})
            print(f"\nN{idx}. [{na.get('cups') or 'N/A'}] {na.get('name')} (serviceID={na.get('serviceID')}, planID={na.get('planID')})")
            print(f"   • Cupos para tu plan: {na.get('slots_found_count', 0)} | Cupos otros planes: {na.get('general_slots_other_plans_count', 0)}")
            print(f"   • Diagnóstico: {val_na.get('reasoning')}")
        print("-" * 80)

    print("DETALLE POR CITA AGENDADA:")

    for i, appt in enumerate(res.get("appointments_evaluated", []), 1):
        spec = appt.get("specialty")
        serv = appt.get("service")
        fecha = f"{appt.get('date')} {appt.get('time')}"
        doc = appt.get("doctor")
        slots = appt.get("slots_found_count", 0)
        val = appt.get("validation", {})
        reprog = appt.get("rescheduled", False)

        print(f"\n{i}. [{spec}] {serv} (serviceID={appt.get('serviceID')}, planID={appt.get('planID')})")
        print(f"   • Cita Actual: {fecha} ({doc})")
        if appt.get("skipped_by_filter"):
            print(f"   • Estado: OMITIDA POR FILTRO ({val.get('reasoning')})")
            continue
        print(f"   • Cupos en Portal HUSI: {slots} cupo(s) encontrado(s)")
        if reprog:
            slot = val.get("selected_slot", {})
            print(f"   • 🚀 ¡REPROGRAMACIÓN EXITOSA!: Nueva fecha {slot.get('date')} {slot.get('time')} ({slot.get('doctor')}) | Adelantada {slot.get('daysEarlier')} días")
        elif val.get("dry_run_would_reschedule"):
            slot = val.get("selected_slot", {})
            print(f"   • 🧪 DRY-RUN: Reprogramaría a {slot.get('date')} {slot.get('time')} ({slot.get('doctor')}) | Adelanto {slot.get('daysEarlier')} días")
        elif slots > 0:
            print(f"   • Diagnóstico: {val.get('reasoning')}")
            print(f"   • Decisión: PRESERVAR CITA ACTUAL (Se mantiene tu fecha)")
        else:
            print(f"   • Diagnóstico: No hay cupos disponibles en este momento.")
            print(f"   • Decisión: SIN CUPOS (Continuar monitoreo)")

    print("-" * 80)
    crit = res.get("criteria", {})
    print(f"⚙️ Criterios: Horario={crit.get('preferred_time')} | Doctor={crit.get('preferred_doctor')} | Modalidad={crit.get('modality')} | MínFecha={crit.get('min_date') or 'Sin límite'} | MáxFecha={crit.get('max_date') or 'Sin límite'}")
    if res.get("booked_new") or res.get("rescheduled"):
        print("🎉 ESTADO FINAL: ¡ACCIÓN CONFIRMADA EN HUSI! Notificación enviada.")
    else:
        print("✅ ESTADO FINAL: Sondeo exitoso. Citas vigentes preservadas (Sin cambios necesarios).")
    print("=" * 80 + "\n")

def escribir_log_privado(filepath, resultado, iteracion=None):
    """Guarda el reporte Markdown sin anonimizar en un archivo local para cifrado posterior."""
    if not filepath:
        return
    try:
        ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        encabezado = f"---\n### Sondeo {ahora}" + (f" (Iteración {iteracion})" if iteracion is not None else "") + "\n\n"
        with open(filepath, "a", encoding="utf-8") as f:
            f.write(encabezado + generar_reporte_markdown(resultado, redact=False) + "\n\n")
    except Exception as e:
        print(f"[Aviso] No se pudo escribir el log privado: {e}", file=sys.stderr)

def main():
    parser = argparse.ArgumentParser(description="Bot Multiagente Autónomo HUSI - Cobertura Multi-Citas")
    parser.add_argument("--mode", type=str, default="reschedule", choices=["reschedule", "monitor", "dry-run", "test-email"], help="Modo de ejecución")
    parser.add_argument("--duration-hours", type=float, default=3.0, help="Duración máxima de la sesión continua en horas (ej. 3.0)")
    parser.add_argument("--summary", action="store_true", help="Imprimir resumen visual en consola")
    parser.add_argument("--no-json", action="store_true", help="Omitir volcado JSON completo en stdout (más rápido en GitHub Actions)")
    parser.add_argument("--redact-logs", action="store_true", help="Anonimizar datos personales y médicos en logs públicos")
    parser.add_argument("--private-log-file", type=str, default=os.environ.get("PRIVATE_LOG_FILE", ""), help="Archivo local opcional para guardar reporte Markdown sin anonimizar")
    parser.add_argument("--daemon", action="store_true", help="Ejecutar en bucle continuo de sondeo según POLLING_INTERVAL_MINUTES")
    parser.add_argument("--interval", type=int, help="Intervalo de sondeo en minutos")
    parser.add_argument("--time", type=str, choices=["morning", "afternoon", "any"], help="Preferencia de horario")
    parser.add_argument("--doctor", type=str, help="Preferencia de doctor ('same_doctor', 'any' o nombre)")
    parser.add_argument("--modality", type=str, choices=["presencial", "virtual", "any"], help="Modalidad")
    parser.add_argument("--min-date", type=str, help="Fecha mínima permitida (YYYY-MM-DD)")
    parser.add_argument("--max-date", type=str, help="Fecha máxima permitida (YYYY-MM-DD)")
    parser.add_argument("--url", type=str, help="URL de la plataforma médica HUSI")
    parser.add_argument("--doc-type", type=str, help="Tipo de documento (1: CC)")
    parser.add_argument("--doc-num", type=str, help="Número de documento")
    parser.add_argument("--password", type=str, help="Contraseña de acceso")
    
    args = parser.parse_args()
    config = HusiConfig(args)

    if config.mode == "test-email":
        notificador = HusiNotifierAgent(config)
        notif_res = notificador.notificar_prueba()
        if config.redact_logs:
            notif_res = {**notif_res, "recipient": "[ANONIMIZADO]"}
        out = {
            "success": bool(notif_res.get("email_sent")),
            "mode": "test-email",
            "notification": notif_res
        }
        step_summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
        if step_summary_file:
            try:
                status_line = "✅ Correo de prueba enviado exitosamente." if out["success"] else "❌ No se pudo enviar el correo SMTP (revisar SMTP_USER/SMTP_PASS/NOTIFICATION_EMAIL)."
                with open(step_summary_file, "a", encoding="utf-8") as f:
                    f.write(f"## 🧪 Prueba de Notificación HUSI\n\n{status_line}\n")
            except Exception:
                pass
        print(json.dumps(out, indent=2, ensure_ascii=False))
        sys.exit(0 if out["success"] else 1)

    validation_errors = config.validate()
    if validation_errors:
        print(json.dumps({"error": "Configuración inválida", "details": validation_errors}, indent=2))
        sys.exit(1)

    if not args.daemon:
        # Modo de pase único (para la API o GitHub Actions individual)
        resultado = ejecutar_sondeo(config)

        # Si corre en GitHub Actions, escribir reporte Markdown en GITHUB_STEP_SUMMARY
        step_summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
        if step_summary_file:
            try:
                with open(step_summary_file, "a", encoding="utf-8") as f:
                    f.write(generar_reporte_markdown(resultado, redact=config.redact_logs) + "\n")
            except Exception as e:
                print(f"[Aviso] No se pudo escribir en GITHUB_STEP_SUMMARY: {e}", file=sys.stderr)

        # Si se solicita log privado sin anonimizar (para cifrado posterior)
        escribir_log_privado(args.private_log_file, resultado)

        # Si se solicita resumen o si corre en GitHub Actions, imprimir tabla en consola
        if args.summary or os.environ.get("GITHUB_ACTIONS"):
            imprimir_reporte_consola(resultado, redact=config.redact_logs)

        # Imprimir el JSON para consumidores como server.ts salvo que se pida --no-json o --redact-logs
        if not args.no_json and not config.redact_logs:
            print(json.dumps(resultado, indent=2, ensure_ascii=False))
    else:
        # Modo Bucle Continuo (Daemon) por bloques de tiempo (ej. 3 horas continuas)
        interval_secs = config.polling_interval_minutes * 60
        duration_hours = args.duration_hours
        start_time = datetime.now()
        end_time = start_time + timedelta(hours=duration_hours)

        print("=" * 80, flush=True)
        print("🏥 INICIANDO SESIÓN CONTINUA DE VIGILANCIA HUSI", flush=True)
        print("=" * 80, flush=True)
        print(f"• Frecuencia: Cada {config.polling_interval_minutes} minutos exactos", flush=True)
        print(f"• Duración de la sesión: {duration_hours} horas (hasta {end_time.strftime('%Y-%m-%d %H:%M:%S')})", flush=True)
        print(f"• Portal URL: {config.base_url}", flush=True)
        print(f"• Paciente: {'[ANONIMIZADO]' if config.redact_logs else f'C.C. {config.doc_num}'}", flush=True)
        print(f"• Criterios: Horario={config.preferred_time} | Modalidad={config.modality} | LogsAnonimizados={config.redact_logs}", flush=True)
        print("=" * 80 + "\n", flush=True)

        iteracion = 1
        while datetime.now() < end_time:
            ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{ahora}] [Iteración {iteracion}] Consultando portal HUSI...", flush=True)
            resultado = ejecutar_sondeo(config)

            # Actualizar reporte Markdown en vivo para GitHub Actions Summary
            step_summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
            if step_summary_file:
                try:
                    with open(step_summary_file, "w", encoding="utf-8") as f:
                        f.write(generar_reporte_markdown(resultado, redact=config.redact_logs) + f"\n\n*Sesión en vivo iniciada a las {start_time.strftime('%H:%M:%S')}. Último chequeo: {ahora} (Iteración {iteracion})*\n")
                except Exception:
                    pass

            escribir_log_privado(args.private_log_file, resultado, iteracion=iteracion)

            imprimir_reporte_consola(resultado, redact=config.redact_logs)

            if resultado.get("booked_new") or resultado.get("rescheduled"):
                print("🎉 ¡ACCIÓN CONFIRMADA EN HUSI! Alerta privada enviada.", flush=True)

            remaining_secs = (end_time - datetime.now()).total_seconds()
            if remaining_secs <= interval_secs:
                print(f"\n⏱️ Sesión continua de {duration_hours} horas finalizada con éxito.", flush=True)
                break

            print(f"⏳ Esperando exactamente {config.polling_interval_minutes} minutos para la siguiente verificación... (Restan {int(remaining_secs / 60)} min en esta sesión)\n", flush=True)
            iteracion += 1
            time.sleep(interval_secs)

if __name__ == "__main__":
    main()
