"""
Módulo de Analítica de Visualizaciones y Audiencia del Portal Ciudadano.
Registra vistas por sección, visitantes reales únicos (anonimizados) y eventos
de interacción sin afectar el rendimiento de las vistas públicas.
"""
import hashlib
import logging
from django.conf import settings
from django.db.models import F
from django.utils import timezone
from ciudadano.models import (
    ResumenVisitaSeccion,
    VisitanteDiario,
    EventoAnaliticaDiario,
)

logger = logging.getLogger(__name__)

# Firmas comunes de bots, rastreadores y previsualizadores de enlaces
BOT_USER_AGENTS = (
    'bot', 'crawler', 'spider', 'slurp', 'curl', 'wget',
    'python-requests', 'headless', 'whatsapp', 'facebookexternalhit',
    'bingpreview', 'uptime', 'pingdom', 'lighthouse', 'gtmetrix',
)

SECCIONES_VALIDAS = {clave for clave, _ in ResumenVisitaSeccion.SECCIONES}
EVENTOS_VALIDOS = {clave for clave, _ in EventoAnaliticaDiario.TIPOS_EVENTO}


def es_bot_o_peticion_excluida(request):
    """Determina si la petición proviene de un bot, crawler o llamada AJAX/fetch."""
    ua = (request.META.get('HTTP_USER_AGENT') or '').lower()
    if not ua or any(firma in ua for firma in BOT_USER_AGENTS):
        return True
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return True
    return False


def mapear_ruta_a_seccion(path):
    """
    Asocia la ruta URL solicitada a una sección oficial del portal.
    Retorna None si la ruta no debe contabilizarse (panel, admin, api, estáticos).
    """
    if not path:
        return None

    prefijos_excluidos = ('/panel/', '/admin/', '/api/', '/static/', '/media/', '/favicon.ico')
    if path.startswith(prefijos_excluidos):
        return None

    if path == '/':
        return 'inicio'
    if path.startswith('/circuitos/') or path.startswith('/mis-circuitos/') or path.startswith('/inscribir-circuito/'):
        return 'recorridos'
    if path.startswith('/noticias/'):
        return 'noticias'
    if path.startswith('/noticia/'):
        return 'noticia_detalle'
    if path.startswith('/comercios/'):
        return 'comercios'
    if path.startswith('/comercio/'):
        return 'comercio_detalle'
    if path.startswith('/contacto/') or path.startswith('/inscripcion/'):
        return 'contacto'
    if path.startswith('/login/'):
        return 'login'
    if path.startswith('/mi-progreso/'):
        return 'mi_progreso'
    if path.startswith('/mapa-carrera/'):
        return 'mapa_carrera'
    return None


def obtener_ip_cliente(request):
    """Obtiene la IP del cliente considerando proxies reversos (cPanel / Passenger)."""
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        return x_forwarded_for.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', '0.0.0.0')


def obtener_hash_visitante(request):
    """Genera un hash SHA-256 anónimo diario para identificar visitantes únicos sin guardar IPs."""
    ip = obtener_ip_cliente(request)
    ua = request.META.get('HTTP_USER_AGENT', '')
    base = f"{ip}|{ua}|{settings.SECRET_KEY}"
    return hashlib.sha256(base.encode('utf-8')).hexdigest()


def registrar_vista_pagina(request, response):
    """
    Contabiliza una vista válida (GET 200 HTML) por sección y actualiza visitantes únicos diarios.
    """
    try:
        if request.method != 'GET' or getattr(response, 'status_code', None) != 200:
            if not request.path.startswith(('/static/', '/media/', '/favicon.ico', '/panel/', '/admin/', '/api/')):
                logger.warning("[ANALITICA] Omitida por metodo/status: %s %s status=%s", request.method, request.path, getattr(response, 'status_code', None))
            return
        content_type = (response.get('Content-Type') or '').lower()
        if 'text/html' not in content_type:
            if not request.path.startswith(('/static/', '/media/', '/favicon.ico', '/panel/', '/admin/', '/api/')):
                logger.warning("[ANALITICA] Omitida por Content-Type: %s ct=%s", request.path, content_type)
            return

        seccion = mapear_ruta_a_seccion(request.path)
        if not seccion or seccion not in SECCIONES_VALIDAS:
            if not request.path.startswith(('/static/', '/media/', '/favicon.ico', '/panel/', '/admin/', '/api/')):
                logger.warning("[ANALITICA] Ruta sin seccion mapeada: path=%s", request.path)
            return

        if es_bot_o_peticion_excluida(request):
            logger.warning("[ANALITICA] Peticion excluida (bot/ajax): path=%s ua=%s", request.path, request.META.get('HTTP_USER_AGENT', '')[:60])
            return

        hoy = timezone.localdate()
        visitor_hash = obtener_hash_visitante(request)
        es_autenticado = bool(getattr(request, 'user', None) and request.user.is_authenticated)
        logger.warning("[ANALITICA] Capturando vista: seccion=%s fecha=%s hash=%s", seccion, hoy, visitor_hash[:8])

        # 1. Garantizar fila del día para la sección e incrementar vistas totales
        resumen, _ = ResumenVisitaSeccion.objects.get_or_create(fecha=hoy, seccion=seccion)
        incremento_unicos = 0

        # 2. Verificar si el visitante ya recorrió esta sección hoy
        visitante, creado = VisitanteDiario.objects.get_or_create(
            fecha=hoy,
            visitor_hash=visitor_hash,
            defaults={
                'secciones_vistas': [seccion],
                'es_autenticado': es_autenticado,
            },
        )
        if creado:
            incremento_unicos = 1
        else:
            secciones = list(visitante.secciones_vistas or [])
            hubo_cambio = False
            if seccion not in secciones:
                secciones.append(seccion)
                visitante.secciones_vistas = secciones
                incremento_unicos = 1
                hubo_cambio = True
            if es_autenticado and not visitante.es_autenticado:
                visitante.es_autenticado = True
                hubo_cambio = True
            if hubo_cambio:
                visitante.save(update_fields=['secciones_vistas', 'es_autenticado'])

        if incremento_unicos:
            ResumenVisitaSeccion.objects.filter(pk=resumen.pk).update(
                vistas_totales=F('vistas_totales') + 1,
                visitantes_unicos=F('visitantes_unicos') + 1,
            )
        else:
            ResumenVisitaSeccion.objects.filter(pk=resumen.pk).update(
                vistas_totales=F('vistas_totales') + 1,
            )
        resumen.refresh_from_db()
        logger.warning(
            "[ANALITICA] Vista guardada OK: seccion=%s nuevo_unico=%s total_bd=%s unicos_bd=%s",
            seccion,
            bool(incremento_unicos),
            resumen.vistas_totales,
            resumen.visitantes_unicos,
        )
    except Exception as exc:
        logger.warning("[ANALITICA ERROR] No se pudo guardar la vista: %s", exc, exc_info=True)


def registrar_evento_analitica(tipo_evento, referencia_id=0):
    """
    Incrementa el contador diario de un evento específico (noticia compartida, clic, etc.).
    """
    if tipo_evento not in EVENTOS_VALIDOS:
        return False
    try:
        ref_id = int(referencia_id or 0)
        if ref_id < 0:
            ref_id = 0
    except (TypeError, ValueError):
        ref_id = 0

    try:
        hoy = timezone.localdate()
        evento, _ = EventoAnaliticaDiario.objects.get_or_create(
            fecha=hoy,
            tipo_evento=tipo_evento,
            referencia_id=ref_id,
        )
        EventoAnaliticaDiario.objects.filter(pk=evento.pk).update(cantidad=F('cantidad') + 1)
        logger.warning("[ANALITICA] Evento guardado OK: tipo=%s ref=%s fecha=%s", tipo_evento, ref_id, hoy)
        return True
    except Exception as exc:
        logger.warning("[ANALITICA ERROR] No se pudo guardar el evento %s: %s", tipo_evento, exc, exc_info=True)
        return False
