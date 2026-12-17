"""
AI Budtender Chat Views

STORAGE ARCHITECTURE:
- Chat messages: Stored in both browser localStorage (UX) and database (analysis)
- Session metadata: Stored in database for analytics (user count, message count, response times)
- Message content: Logged to ChatMessage for LLM-driven quality analysis and JSONL export
"""

from django.http import JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django.utils.decorators import method_decorator
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.models import AnonymousUser
from django.views import View
from django.conf import settings
from django.utils import timezone
from django.core.exceptions import ValidationError
from .models import ChatConfiguration, APIKey, ChatSession, ChatMessage
from .rate_limiter import check_rate_limit, RateLimitExceeded
import json
import requests
from uuid import UUID, uuid4
from django.db import transaction
from django.db.models import F
from django.utils.crypto import salted_hmac
import time
import logging

logger = logging.getLogger(__name__)


def get_client_ip(request):
    """Get client IP address from request"""
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0].strip()
    else:
        x_real_ip = request.META.get('HTTP_X_REAL_IP')
        if x_real_ip:
            ip = x_real_ip
        else:
            ip = request.META.get('REMOTE_ADDR')
    return ip


def authenticate_api_key(request):
    """Authenticate API key from request headers"""
    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    
    if auth_header.startswith('Bearer '):
        api_key_value = auth_header[7:]  # Remove 'Bearer ' prefix
        try:
            api_key = APIKey.objects.get(key=api_key_value, is_active=True)
            api_key.mark_used()
            return api_key
        except APIKey.DoesNotExist:
            pass
    
    return None


def _can_reuse_chat_session(session, request, client_ip):
    """Check whether a session_id can be safely reused for this request."""
    user = getattr(request, 'user', AnonymousUser())

    if user.is_authenticated:
        if session.user_id == user.id:
            return True
        return session.user_id is None and session.ip_address == client_ip

    return session.user_id is None and session.ip_address == client_ip


def _get_reusable_chat_session(request, session_id, client_ip):
    """Return a safe reusable chat session or None."""
    if not session_id:
        return None

    try:
        session = ChatSession.objects.get(session_id=session_id, is_active=True)
    except (ChatSession.DoesNotExist, ValidationError):
        return None

    if not _can_reuse_chat_session(session, request, client_ip):
        return None

    if request.user.is_authenticated and session.user_id is None:
        session.user = request.user
        session.save(update_fields=['user'])

    return session


def _chat_attempt(request, data, client_ip, api_key=None):
    """Keep the original session even if the stream fails before metadata."""
    try:
        request_id = UUID(str(data.get('request_id')))
    except ValueError:
        request_id = uuid4()
    sid = data.get('session_id')
    session = _get_reusable_chat_session(request, sid, client_ip)
    if session:
        return session, request_id
    user = request.user if request.user.is_authenticated else None
    defaults = dict(user=user, ip_address=client_ip,
                    user_agent=request.META.get('HTTP_USER_AGENT', ''), api_key=api_key)
    if not sid and data.get('request_id'):
        # Never use a client-supplied ID as the session key.
        key = f'{request_id}:{client_ip}:{user.pk if user else "-"}'
        digest = salted_hmac('chat.first.turn', key, algorithm='sha256').digest()
        session, created = ChatSession.objects.get_or_create(
            session_id=UUID(bytes=digest[:16], version=4), defaults=defaults,
        )
        if created or (session.is_active and _can_reuse_chat_session(session, request, client_ip)):
            return session, request_id
    return ChatSession.objects.create(**defaults), request_id


@transaction.atomic
def _save_turn(session, request_id, message, metadata, text, client_ip, duration):
    """Write a completed user/assistant pair once, regardless of transport."""
    if not text:
        return
    session = ChatSession.objects.select_for_update().get(pk=session.pk)
    if session.messages.filter(request_id=request_id).exists():
        return
    filters = metadata.get('filters_applied') or {}
    warnings = metadata.get('warnings') or []
    status = filters.get('outcome') or 'completed'
    if metadata.get('is_fallback'):
        status = 'analysis_unavailable'
    elif warnings:
        status = warnings[0]
    common = dict(session=session, request_id=request_id, ip_address=client_ip)
    ChatMessage.objects.create(message_type='user', content=message, **common)
    ChatMessage.objects.create(
        message_type='ai', content=text, response_status=status,
        analysis_source=filters.get('analysis_source'),
        recommended_strains=metadata.get('recommended_strains', []),
        api_response_time_ms=duration,
        query_type=metadata.get('query_type', 'unknown'),
        detected_intent=metadata.get('detected_intent'),
        confidence_score=metadata.get('confidence'), **common,
    )
    session.message_count = F('message_count') + 2
    session.language = metadata.get('language') or session.language
    session.save(update_fields=['message_count', 'language', 'last_activity_at'])


@method_decorator(csrf_exempt, name='dispatch')
class ChatConfigView(View):
    """Get current chat configuration for frontend"""
    
    def get(self, request):
        config = ChatConfiguration.get_config()
        
        # Don't expose sensitive data to frontend
        return JsonResponse({
            'api_base_url': config.api_base_url,
            'max_history': config.max_history,
            'is_active': config.is_active,
            'websocket_url': config.websocket_url,
        })


@method_decorator(csrf_exempt, name='dispatch')
class ChatProxyView(View):
    """Proxy chat requests to canagent API with authentication and logging"""
    
    def post(self, request):
        try:
            # Get configuration
            config = ChatConfiguration.get_config()
            if not config.is_active:
                return JsonResponse({
                    'error': 'Chat service is currently disabled'
                }, status=503)

            # Check rate limit by IP address
            client_ip = get_client_ip(request)
            try:
                check_rate_limit(
                    client_ip,
                    request.user if request.user.is_authenticated else None,
                )
            except RateLimitExceeded as e:
                response = JsonResponse({
                    'error': 'Rate limit exceeded. Please try again later.',
                    'retry_after_seconds': e.retry_after_seconds
                }, status=429)
                # Standard hint for clients that don't parse JSON
                response['Retry-After'] = str(e.retry_after_seconds)
                return response

            # Authenticate API key if required
            api_key = None
            if config.api_key:
                api_key = authenticate_api_key(request)
                if not api_key:
                    return JsonResponse({
                        'error': 'Invalid or missing API key'
                    }, status=401)
            
            # Parse request data
            try:
                data = json.loads(request.body)
                message = data.get('message', '').strip()
                history = data.get('history', [])
            except json.JSONDecodeError:
                return JsonResponse({'error': 'Invalid JSON data'}, status=400)
            
            if not message:
                return JsonResponse({'error': 'Message is required'}, status=400)

            max_length = getattr(settings, 'CHAT_MAX_MESSAGE_LENGTH', 2000)
            if len(message) > max_length:
                return JsonResponse({
                    'error': f'Message too long. Maximum {max_length} characters.'
                }, status=400)

            session, request_id = _chat_attempt(request, data, client_ip, api_key)

            # Forward request to canagent API
            api_start_time = time.time()
            
            canagent_url = f"{config.api_base_url}/api/v1/chat/ask/"
            headers = {'Content-Type': 'application/json'}
            
            # Add API key if configured
            if config.api_key:
                headers['Authorization'] = f'Bearer {config.api_key}'
            
            # Determine language for API request
            client_language = data.get('language')
            request_language = getattr(request, 'LANGUAGE_CODE', 'es')
            final_language = client_language or request_language

            payload = {
                'message': message,
                'request_id': str(request_id),
                'history': history[-config.max_history:],  # Limit history
                'session_id': str(session.session_id),  # Use Django session_id, not client's
                'source_platform': 'cannamente',  # Platform identification
                'language': final_language  # Language preference
            }
            
            try:
                response = requests.post(
                    canagent_url,
                    json=payload,
                    headers=headers,
                    timeout=30
                )
                
                api_response_time = int((time.time() - api_start_time) * 1000)
                
                if response.status_code == 200:
                    response_data = response.json()
                    
                    response_data['session_id'] = str(session.session_id)
                    _save_turn(session, request_id, message, response_data,
                               response_data.get('response'), client_ip, api_response_time)
                    return JsonResponse(response_data)
                
                else:
                    error_msg = f"API request failed: {response.status_code}"
                    ChatMessage.objects.create(
                        session=session,
                        message_type='error',
                        content=error_msg,
                        api_response_time_ms=api_response_time,
                        ip_address=client_ip
                    )
                    return JsonResponse({'error': error_msg}, status=response.status_code)
                    
            except requests.exceptions.RequestException:
                error_msg = "Failed to connect to AI service"
                ChatMessage.objects.create(
                    session=session,
                    message_type='error',
                    content=error_msg,
                    ip_address=client_ip
                )
                return JsonResponse({'error': error_msg}, status=502)
                
        except Exception as e:
            return JsonResponse({'error': 'Internal server error'}, status=500)



@method_decorator(csrf_exempt, name='dispatch')
class ChatStreamView(View):
    """
    SSE streaming proxy: forwards /api/v1/chat/ask/stream from canagent to the browser.

    Protocol (matches canagent SSE format):
      data: {"type": "metadata", "data": {...strains, session_id, ...}}
      data: {"type": "response_chunk", "text": "..."}
      data: {"type": "done"}
    """

    def post(self, request):
        try:
            config = ChatConfiguration.get_config()
            if not config.is_active:
                def _disabled():
                    yield f'data: {json.dumps({"type": "error", "message": "Chat service is currently disabled"})}\n\n'
                return StreamingHttpResponse(_disabled(), content_type='text/event-stream', status=503)

            client_ip = get_client_ip(request)
            try:
                check_rate_limit(
                    client_ip,
                    request.user if request.user.is_authenticated else None,
                )
            except RateLimitExceeded as e:
                retry_after = e.retry_after_seconds  # capture before Python 3 deletes 'e'
                def _rate_limited():
                    yield f'data: {json.dumps({"type": "error", "message": "Rate limit exceeded", "retry_after": retry_after})}\n\n'
                resp = StreamingHttpResponse(_rate_limited(), content_type='text/event-stream', status=429)
                resp['Retry-After'] = str(retry_after)
                return resp

            try:
                data = json.loads(request.body)
                message = data.get('message', '').strip()
            except json.JSONDecodeError:
                def _bad_json():
                    yield f'data: {json.dumps({"type": "error", "message": "Invalid JSON"})}\n\n'
                return StreamingHttpResponse(_bad_json(), content_type='text/event-stream', status=400)

            if not message:
                def _no_message():
                    yield f'data: {json.dumps({"type": "error", "message": "Message is required"})}\n\n'
                return StreamingHttpResponse(_no_message(), content_type='text/event-stream', status=400)

            if len(message) > getattr(settings, 'CHAT_MAX_MESSAGE_LENGTH', 2000):
                return JsonResponse({'error': 'Message too long'}, status=400)
            django_session, request_id = _chat_attempt(request, data, client_ip)

            canagent_url = f"{config.api_base_url}/api/v1/chat/ask/stream"
            headers = {'Content-Type': 'application/json'}
            if config.api_key:
                headers['Authorization'] = f'Bearer {config.api_key}'

            client_language = data.get('language')
            final_language = client_language or getattr(request, 'LANGUAGE_CODE', 'es')

            payload = {
                'message': message,
                'request_id': str(request_id),
                'session_id': str(django_session.session_id),
                'language': final_language,
                'source_platform': 'cannamente',
            }

            api_start_time = time.time()

            def event_stream():
                # Accumulators for message logging
                response_chunks = []
                metadata = {}

                try:
                    with requests.post(
                        canagent_url,
                        json=payload,
                        headers=headers,
                        timeout=60,
                        stream=True,
                    ) as r:
                        r.raise_for_status()
                        for raw_line in r.iter_lines(chunk_size=None, decode_unicode=True):
                            if raw_line and raw_line.startswith('data: '):
                                try:
                                    chunk = json.loads(raw_line[6:])
                                except (json.JSONDecodeError, ValueError):
                                    yield f"{raw_line}\n\n"
                                    continue

                                chunk_type = chunk.get('type')

                                if chunk_type == 'metadata':
                                    meta = chunk.get('data', {})
                                    metadata.update(meta)

                                elif chunk_type == 'response_chunk':
                                    text = chunk.get('text') or chunk.get('content')
                                    if text:
                                        response_chunks.append(text)

                                elif chunk_type == 'done':
                                    if chunk.get('warnings'):
                                        metadata['warnings'] = chunk['warnings']
                                    text = ''.join(response_chunks) or metadata.get('response')
                                    try:
                                        _save_turn(
                                            django_session, request_id, message, metadata, text,
                                            client_ip, int((time.time() - api_start_time) * 1000),
                                        )
                                    except Exception as exc:
                                        logger.error("Stream log failed (%s)", type(exc).__name__)
                                    yield f"{raw_line}\n\n"
                                    return

                                yield f"{raw_line}\n\n"

                            elif raw_line:
                                yield f"{raw_line}\n\n"
                except requests.exceptions.RequestException:
                    yield f'data: {json.dumps({"type": "error", "message": "AI service unavailable"})}\n\n'

            response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
            response['Cache-Control'] = 'no-cache'
            response['X-Accel-Buffering'] = 'no'
            response['Access-Control-Allow-Origin'] = '*'
            return response

        except Exception as e:
            logger.exception("ChatStreamView error")
            def _err():
                yield f'data: {json.dumps({"type": "error", "message": "Internal server error"})}\n\n'
            return StreamingHttpResponse(_err(), content_type='text/event-stream', status=500)


@require_http_methods(["GET"])
def chat_health(request):
    """Health check endpoint for chat service"""
    config = ChatConfiguration.get_config()
    
    # Test canagent API connectivity
    canagent_status = 'unknown'
    try:
        response = requests.get(f"{config.api_base_url}/api/v1/ping/", timeout=5)
        canagent_status = 'healthy' if response.status_code == 200 else 'unhealthy'
    except:
        canagent_status = 'unreachable'
    
    return JsonResponse({
        'status': 'healthy' if config.is_active else 'disabled',
        'chat_active': config.is_active,
        'canagent_api': canagent_status,
        'timestamp': timezone.now().isoformat()
    })


@staff_member_required
@require_http_methods(["GET"])
def chat_stats(request):
    """Get basic chat statistics (staff only)"""
    active_sessions = ChatSession.objects.filter(is_active=True).count()
    total_messages = ChatMessage.objects.count()
    total_sessions = ChatSession.objects.count()
    
    return JsonResponse({
        'active_sessions': active_sessions,
        'total_messages': total_messages,
        'total_sessions': total_sessions
    })
