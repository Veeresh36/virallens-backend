import secrets
import urllib.parse
import requests
from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.shortcuts import redirect
from django.utils import timezone
from django.middleware.csrf import get_token
from django.views.decorators.csrf import ensure_csrf_cookie
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from .models import LoginAttemptTracker, User


def _get_client_ip(request) -> str:
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    if xff:
        return xff.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', 'unknown')


def _user_payload(user: User) -> dict:
    return {
        'id': str(user.id),
        'email': user.email,
        'name': user.name or user.email.split('@')[0],
        'avatar_url': user.avatar_url,
    }


@api_view(['GET'])
@permission_classes([AllowAny])
@ensure_csrf_cookie
def csrf_view(request):
    return Response({'detail': 'CSRF cookie set.', 'csrfToken': get_token(request)})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def me_view(request):
    return Response({'user': _user_payload(request.user)})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def logout_view(request):
    logout(request)
    return Response({'detail': 'Logged out successfully.'})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([ScopedRateThrottle])
def register_view(request):
    request.throttle_scope = 'auth'
    email = (request.data.get('email') or '').strip().lower()
    password = request.data.get('password') or ''
    name = (request.data.get('name') or '').strip()[:150]

    if not email or '@' not in email or len(email) > 254:
        return Response({'error': 'Please provide a valid email address.'}, status=status.HTTP_400_BAD_REQUEST)

    if User.objects.filter(email=email).exists():
        return Response({'error': 'An account with this email already exists.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        validate_password(password)
    except ValidationError as exc:
        return Response({'error': ' '.join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

    user = User.objects.create_user(email=email, password=password, name=name)
    login(request, user)
    return Response({'user': _user_payload(user)}, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([ScopedRateThrottle])
def login_view(request):
    request.throttle_scope = 'auth'
    email = (request.data.get('email') or '').strip().lower()
    password = request.data.get('password') or ''
    ip = _get_client_ip(request)

    if not email or not password:
        return Response({'error': 'Email and password are required.'}, status=status.HTTP_400_BAD_REQUEST)

    email_tracker, _ = LoginAttemptTracker.objects.get_or_create(identifier=f'email:{email}')
    ip_tracker, _ = LoginAttemptTracker.objects.get_or_create(identifier=f'ip:{ip}')

    if email_tracker.is_locked() or ip_tracker.is_locked():
        locked_until = email_tracker.locked_until or ip_tracker.locked_until
        remaining_mins = max(1, int((locked_until - timezone.now()).total_seconds() // 60)) if locked_until else 60
        return Response(
            {'error': f'Too many failed login attempts. Account locked for {remaining_mins} minute(s).'},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    user = authenticate(request, username=email, password=password)
    if user is None:
        email_tracker.record_failure()
        ip_tracker.record_failure()
        remaining = max(0, LoginAttemptTracker.MAX_ATTEMPTS - email_tracker.failed_attempts)
        if remaining == 0:
            return Response(
                {'error': 'Too many failed login attempts. Account locked for 60 minutes.'},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        return Response(
            {'error': f'Invalid email or password. {remaining} attempt(s) remaining before 1-hour lockout.'},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    email_tracker.reset()
    ip_tracker.reset()
    login(request, user)
    return Response({'user': _user_payload(user)})


@api_view(['GET'])
@permission_classes([AllowAny])
def google_login_view(request):
    if not settings.GOOGLE_CLIENT_ID or not settings.GOOGLE_CLIENT_SECRET:
        return Response(
            {'error': 'Google OAuth is not configured on this server.'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    state = secrets.token_urlsafe(32)
    request.session['oauth_state'] = state
    params = {
        'client_id': settings.GOOGLE_CLIENT_ID,
        'redirect_uri': settings.GOOGLE_REDIRECT_URI,
        'response_type': 'code',
        'scope': 'openid email profile',
        'state': state,
        'access_type': 'online',
        'prompt': 'select_account',
    }
    url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"
    return redirect(url)


@api_view(['GET'])
@permission_classes([AllowAny])
def google_callback_view(request):
    state = request.GET.get('state')
    expected_state = request.session.pop('oauth_state', None)
    if not state or not expected_state or not secrets.compare_digest(state, expected_state):
        return redirect(f"{settings.FRONTEND_URL}/?auth_error=invalid_state")

    code = request.GET.get('code')
    if not code:
        return redirect(f"{settings.FRONTEND_URL}/?auth_error=missing_code")

    token_resp = requests.post(
        'https://oauth2.googleapis.com/token',
        data={
            'code': code,
            'client_id': settings.GOOGLE_CLIENT_ID,
            'client_secret': settings.GOOGLE_CLIENT_SECRET,
            'redirect_uri': settings.GOOGLE_REDIRECT_URI,
            'grant_type': 'authorization_code',
        },
        timeout=10,
    )
    if token_resp.status_code != 200:
        return redirect(f"{settings.FRONTEND_URL}/?auth_error=token_exchange_failed")

    raw_id_token = token_resp.json().get('id_token')
    if not raw_id_token:
        return redirect(f"{settings.FRONTEND_URL}/?auth_error=missing_id_token")

    try:
        id_info = google_id_token.verify_oauth2_token(
            raw_id_token,
            google_requests.Request(),
            settings.GOOGLE_CLIENT_ID,
        )
    except Exception:
        return redirect(f"{settings.FRONTEND_URL}/?auth_error=invalid_token")

    email = (id_info.get('email') or '').lower()
    sub = id_info.get('sub')
    name = (id_info.get('name') or '')[:150]
    avatar_url = (id_info.get('picture') or '')[:500]

    if not email or not sub:
        return redirect(f"{settings.FRONTEND_URL}/?auth_error=incomplete_profile")

    user, created = User.objects.get_or_create(
        email=email,
        defaults={'google_sub': sub, 'name': name, 'avatar_url': avatar_url},
    )
    if not created:
        updated = False
        if not user.google_sub:
            user.google_sub = sub
            updated = True
        if name and user.name != name:
            user.name = name
            updated = True
        if avatar_url and user.avatar_url != avatar_url:
            user.avatar_url = avatar_url
            updated = True
        if updated:
            user.save(update_fields=['google_sub', 'name', 'avatar_url'])

    login(request, user)
    return redirect(settings.FRONTEND_URL)
